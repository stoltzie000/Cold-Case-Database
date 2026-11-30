"""Opt-in local RSS/Atom monitoring with public-destination fetch checks."""

from __future__ import annotations

import hashlib
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import SplitResult, urljoin, urlsplit

from coldcase.store import Store, utc_now

MAX_FEED_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 20
REDIRECT_LIMIT = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def resolve_public_https(url: str) -> tuple[SplitResult, list[str]]:
    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        parsed.scheme != "https" or not host or parsed.username or parsed.password
        or "%" in host
    ):
        raise ValueError("only absolute HTTPS feed URLs without credentials are allowed")
    try:
        port = parsed.port or 443
    except ValueError as error:
        raise ValueError("feed URL has an invalid port") from error
    if port != 443:
        raise ValueError("feed URL must use the standard HTTPS port")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [
                ipaddress.ip_address(result[4][0].split("%", 1)[0])
                for result in socket.getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
            ]
        except (OSError, ValueError) as error:
            raise ValueError("feed host could not be resolved to a public IP") from error
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("feed host must resolve only to public IP addresses")
    return parsed, list(dict.fromkeys(str(address) for address in addresses))


def request_feed_url(url: str) -> tuple[int, str | None, bytes]:
    parsed, addresses = resolve_public_https(url)
    host = parsed.hostname
    port = parsed.port or 443
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    last_error: OSError | http.client.HTTPException | None = None
    for address in addresses:
        connection: http.client.HTTPConnection | None = None
        raw_socket: socket.socket | None = None
        try:
            raw_socket = socket.create_connection(
                (address, port), timeout=TIMEOUT_SECONDS
            )
            tls_socket = ssl.create_default_context().wrap_socket(
                raw_socket, server_hostname=host
            )
            raw_socket = None
            connection = http.client.HTTPConnection(
                host, port, timeout=TIMEOUT_SECONDS
            )
            connection.sock = tls_socket
            connection.request(
                "GET",
                target,
                headers={
                    "User-Agent": "ColdCaseDatabase/0.1 (local public-feed monitor)",
                    "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml",
                },
            )
            response = connection.getresponse()
            if response.status in REDIRECT_STATUSES:
                return response.status, response.getheader("Location"), b""
            content_length = response.getheader("Content-Length")
            if content_length:
                try:
                    declared_size = int(content_length)
                except ValueError as error:
                    raise ValueError("feed has an invalid Content-Length") from error
                if declared_size > MAX_FEED_BYTES:
                    raise ValueError("feed exceeds the 2 MiB size limit")
            body = response.read(MAX_FEED_BYTES + 1)
            return response.status, None, body
        except (OSError, http.client.HTTPException) as error:
            last_error = error
        finally:
            if connection:
                connection.close()
            elif raw_socket:
                raw_socket.close()
    raise ValueError("could not connect to the public feed host") from last_error


def fetch_feed(url: str) -> bytes:
    current = url
    for _ in range(REDIRECT_LIMIT + 1):
        status, redirect_to, body = request_feed_url(current)
        if status in REDIRECT_STATUSES:
            if not redirect_to:
                raise ValueError("feed redirect did not include a location")
            current = urljoin(current, redirect_to)
            continue
        if status < 200 or status >= 300:
            raise ValueError(f"feed returned HTTP {status}")
        if len(body) > MAX_FEED_BYTES:
            raise ValueError("feed exceeds the 2 MiB size limit")
        if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
            raise ValueError("feed declarations are not accepted")
        return body
    raise ValueError("feed exceeded the redirect limit")


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].casefold()


def child_text(element: ET.Element, *names: str) -> str:
    wanted = set(names)
    for child in element:
        if local_name(child.tag) in wanted:
            text = " ".join(part.strip() for part in child.itertext() if part.strip())
            if text:
                return text
    return ""


def child_link(element: ET.Element) -> str:
    links = [child for child in element if local_name(child.tag) == "link"]
    links.sort(
        key=lambda child: 0 if child.attrib.get(
            "rel", "alternate"
        ).casefold() in {"", "alternate"} else 1
    )
    for child in links:
        if child.attrib.get("href"):
            return child.attrib["href"].strip()
        if child.text and child.text.strip():
            return child.text.strip()
    return ""


class _NoDoctypeTreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("feed declarations are not accepted")


def parse_feed(body: bytes) -> list[dict[str, str]]:
    if len(body) > MAX_FEED_BYTES:
        raise ValueError("feed exceeds the 2 MiB size limit")
    parser = ET.XMLParser(target=_NoDoctypeTreeBuilder())
    parser.feed(body)
    root = parser.close()
    entries = [
        item for item in root.iter()
        if local_name(item.tag) in {"item", "entry"}
    ]
    result = []
    for entry in entries:
        title = child_text(entry, "title")
        link = child_link(entry)
        parsed_link = urlsplit(link)
        if (
            not title or parsed_link.scheme not in {"http", "https"}
            or not parsed_link.hostname or parsed_link.username
            or parsed_link.password
        ):
            continue
        summary = child_text(
            entry, "description", "summary", "content", "encoded"
        )
        summary = html.unescape(re.sub(r"<[^>]*>", " ", summary))
        summary = re.sub(r"\s+", " ", summary).strip()
        result.append({
            "title": title[:500],
            "url": link,
            "guid": child_text(entry, "guid", "id")[:500],
            "published_text": child_text(
                entry, "pubdate", "published", "updated", "date"
            )[:200],
            "summary": summary[:3000],
        })
    return result


def matching_terms(text: str, keywords: list[str]) -> list[str]:
    return [
        term for term in keywords
        if re.search(
            r"(?<!\w)" + re.escape(term) + r"(?!\w)",
            text,
            flags=re.IGNORECASE,
        )
    ]


class FeedMonitor:
    def __init__(self, store: Store) -> None:
        self.store = store

    def run_once(self) -> dict:
        result = {"checked_at": utc_now(), "feeds": []}
        for feed in self.store.list_feeds():
            started_at = utc_now()
            items_seen = 0
            new_hits = 0
            try:
                entries = parse_feed(fetch_feed(feed["url"]))
                items_seen = len(entries)
                for entry in entries:
                    found = matching_terms(
                        entry["title"] + " " + entry["summary"], feed["keywords"]
                    )
                    if found and self.store.save_feed_entry(feed["id"], entry, found):
                        new_hits += 1
                self.store.record_monitor_run(
                    feed["id"], "success", items_seen, new_hits, "", started_at
                )
                result["feeds"].append({
                    "name": feed["name"], "status": "success",
                    "items_seen": items_seen, "new_hits": new_hits,
                })
            except (
                OSError, ValueError, ET.ParseError, http.client.HTTPException,
            ) as error:
                self.store.record_monitor_run(
                    feed["id"], "error", items_seen, new_hits,
                    type(error).__name__, started_at,
                )
                result["feeds"].append({
                    "name": feed["name"], "status": "error",
                    "error_type": type(error).__name__,
                })
        return result

    def run_forever(self, interval_hours: float):
        if not 1 <= interval_hours <= 168:
            raise ValueError("interval_hours must be between 1 and 168")
        while True:
            yield self.run_once()
            time.sleep(interval_hours * 3600)
