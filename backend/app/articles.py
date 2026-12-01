"""Retrieve full X Articles through the authenticated, read-only Twitter CLI."""

import math
import json
import html
import re
import ipaddress
import ssl
import socket
import subprocess
from bs4 import BeautifulSoup
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
import truststore
from readability import Document
from markdownify import markdownify
from app.feed import cli_python_command
from app.twitter_cli import CliExecutionError, CliNotFoundError, CliTimeoutError, InvalidCliOutputError


class ArticleLinkError(ValueError):
    pass


class ArticleContentError(ValueError):
    pass


def _web_url(value: str) -> str:
    """Validate a public web URL before fetching it (including redirect targets)."""
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        if (parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password
                or parsed.port not in {None, 80, 443}):
            raise ValueError()
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise ValueError()
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))
    except (ValueError, TypeError, AttributeError, OSError):
        raise ArticleLinkError("Enter a public http or https article link.") from None


def _structured_article(html: bytes):
    """Use publisher Article JSON-LD when available; it avoids sidebar text in extraction."""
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
                if isinstance(body, str) and len(body.strip()) > 200:
                    author = value.get("author") or {}
                    if isinstance(author, list):
                        author = author[0] if author else {}
                    author_name = author.get("name", "") if isinstance(author, dict) else str(author)
                    found.append((value.get("headline") or value.get("name") or "", body.strip(), author_name,
                                  value.get("datePublished") or ""))
            for item in value.values():
                visit(item)

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            visit(json.loads(script.string or script.get_text()))
        except (json.JSONDecodeError, TypeError):
            continue
    return found[0] if found else ("", "", "", "")


def fetch_web_article(value: str):
    """Fetch and extract a public web article, following only validated redirects."""
    url = _web_url(value)
    try:
        # Some publisher CDNs reject explicitly identified bots with a 403.
        # Use ordinary browser request headers, then still extract only the main article.
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        with httpx.Client(timeout=httpx.Timeout(15, connect=5), headers=headers,
                           verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)) as client:
            for _ in range(6):
                with client.stream("GET", url, follow_redirects=False) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ArticleContentError("This page redirected without a destination.")
                        url = _web_url(urljoin(url, location))
                        continue
                    response.raise_for_status()
                    if "html" not in response.headers.get("content-type", "").lower():
                        raise ArticleContentError("That link did not return an HTML article page.")
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > 5_000_000:
                            raise ArticleContentError("This article page is too large to load.")
                        chunks.append(chunk)
                    page = b"".join(chunks)
                    document = Document(page, url=url)
                    structured_title, structured_body, author_name, published_at = _structured_article(page)
                    title = html.unescape((structured_title or document.title()).strip())
                    soup = BeautifulSoup(page, "html.parser")
                    article_html = next((soup.select_one(selector) for selector in (
                        '[itemprop="articleBody"]', ".post-content", ".article-body",
                        ".article-content", ".entry-content",
                    ) if soup.select_one(selector)), None)
                    if article_html:
                        for node in article_html.select("script, style, iframe, button, .ie-mobile-ad-carousel, .ad-bg-container, [class*='advert'], [id*='advert']"):
                            node.decompose()
                        for node in article_html.find_all(string=lambda value: value and value.strip().lower() == "advertisement"):
                            if node.parent:
                                node.parent.decompose()
                        content = markdownify(str(article_html), heading_style="ATX", strip=["script", "style", "button"]).strip()
                    else:
                        content = ""
                    if not content:
                        content = html.unescape(structured_body) if structured_body else markdownify(document.summary(), heading_style="ATX", strip=["script", "style", "button"]).strip()
                    if not title or not content:
                        raise ArticleContentError("Could not extract readable article text from this page.")
                    words = len(re.findall(r"\S+", content))
                    return {"id": url, "source_url": url, "title": title, "markdown": content,
                            "author_name": author_name, "author_handle": "", "published_at": published_at,
                            "word_count": words, "reading_minutes": max(1, math.ceil(words / 220))}
            raise ArticleContentError("This page redirected too many times.")
    except ArticleContentError:
        raise
    except (httpx.HTTPError, UnicodeError, ValueError) as exc:
        raise ArticleContentError("Could not fetch this article page. It may block automated access; try another link.") from exc


def parse_article_link(value: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").lower().removeprefix("www.")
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


def _read_article(tweet_id):
    command = [*cli_python_command(), "-c",
               "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')",
               str(Path(__file__).with_name("article_bridge.py"))]
    try:
        result = subprocess.run(command, input=json.dumps({"tweet_id": tweet_id}), capture_output=True,
                                text=True, timeout=45, check=False)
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
            host = (urlsplit(url.strip()).hostname or "").lower().removeprefix("www.")
        except (ValueError, AttributeError):
            host = ""
        if host in {"x.com", "twitter.com", "mobile.twitter.com"}:
            raise
        return fetch_web_article(url)
    try:
        result = _read_article(tweet_id)
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise ArticleContentError("The Twitter client could not retrieve this article. Check your Twitter CLI sign-in and access to the original post, then retry.") from exc
    return normalize_article(result, source_url)
