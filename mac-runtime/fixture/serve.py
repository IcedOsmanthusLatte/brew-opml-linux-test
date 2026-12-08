#!/usr/bin/env python3
"""Serve the same two synthetic reading samples until the cutoff request closes the listener."""

import argparse
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import struct
from threading import Lock, Thread
from xml.sax.saxutils import escape, quoteattr
import zlib


PORT = 18765
ITEM_DATE = "Tue, 08 Dec 2026 00:00:00 GMT"
ITEMS = {
    "full": {
        "feed_title": "Brew Fixture Full Feed",
        "title": "Brew Fixture Full Article",
        "guid": "urn:brew:mac-offline:full:v1",
        "body_sentinel": "BREW FULL BODY JUNIPER 4729",
        "image_alt": "Brew Full Fixture Image",
        "image_rgb": (0, 180, 134),
        "paragraphs": (
            "On a clear winter morning, a volunteer opens the garden gate before the rest of the city wakes. "
            "She records the temperature, checks the water level in the barrels, and counts the new leaves "
            "on the juniper planted near the path. The notebook has room for observations rather than "
            "predictions. Each morning she starts a new page, even when nothing appears to have changed.",
            "A visitor coming back after a week sees a different garden. The soil is less damp, the branches "
            "cast longer shadows and a bicycle has returned to the rack beside the bench. The volunteer adds "
            "a small drawing to explain where the bicycle was parked. The drawing matters as much as the "
            "measurements because it lets the next reader find the same place.",
        ),
    },
    "excerpt": {
        "feed_title": "Brew Fixture Excerpt Feed",
        "title": "Brew Fixture Excerpt Article",
        "guid": "urn:brew:mac-offline:excerpt:v1",
        "excerpt_sentinel": "BREW EXCERPT ONLY WILLOW 3051",
        "body_sentinel": "BREW EXCERPT FULL BODY AMBER 6184",
        "image_alt": "Brew Excerpt Fixture Image",
        "image_rgb": (226, 74, 134),
        "paragraphs": (
            "At a small ferry terminal, an old chalkboard tells passengers when the next boat will leave. "
            "The attendant updates it as soon as the crew calls in, even if there are no passengers "
            "waiting. Across the channel, the same information appears on a sheet of paper inside a glass "
            "cabinet. Each terminal keeps its own notes about the weather and the length of the crossing.",
            "A designer studying the route sketches both noticeboards before the tide turns. The drawings "
            "show what a passenger can learn at a glance and where more precise details are available. "
            "When the ferry changes schedule in winter, the designer makes a second visit and compares the "
            "two sketches against the notices still on display.",
        ),
    },
}


def png_chunk(name, data):
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data) & 0xFFFFFFFF)


def image_png(rgb):
    width, height = 240, 120
    rows = []
    for row in range(height):
        color = (34, 41, 52) if row < 9 or row >= height - 9 else rgb
        rows.append(b"\0" + bytes(color) * width)
    return b"\x89PNG\r\n\x1a\n" + b"".join((
        png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)),
        png_chunk(b"sRGB", b"\0"),
        png_chunk(b"IDAT", zlib.compress(b"".join(rows))),
        png_chunk(b"IEND", b""),
    ))


def article_body(name, origin):
    item = ITEMS[name]
    return (
        f'<p>{item["body_sentinel"]}. {item["paragraphs"][0]}</p>'
        f'<p><img src="{origin}/image/{name}.png" alt="{item["image_alt"]}" width="240" height="120"></p>'
        f'<p>{item["paragraphs"][1]}</p>'
    )


def article_html(name, origin):
    item = ITEMS[name]
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<title>{item["title"]}</title></head><body><main><article>'
        f'<h1>{item["title"]}</h1>{article_body(name, origin)}'
        '</article></main></body></html>\n'
    )


def feed_xml(name, origin):
    item = ITEMS[name]
    article_url = f"{origin}/article/{name}"
    if name == "full":
        description = article_body(name, origin)
        encoded = f"<content:encoded><![CDATA[{description}]]></content:encoded>"
    else:
        description = f'<p>{item["excerpt_sentinel"]}. A short extract from the ferry terminal article.</p>'
        encoded = ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        '<channel>'
        f'<title>{escape(item["feed_title"])}</title><link>{article_url}</link>'
        '<description>Controlled sample for the Brew Mac offline reading comparison.</description>'
        '<item>'
        f'<title>{escape(item["title"])}</title><link>{article_url}</link>'
        f'<guid isPermaLink="false">{item["guid"]}</guid><pubDate>{ITEM_DATE}</pubDate>'
        f'<description><![CDATA[{description}]]></description>{encoded}'
        '</item></channel></rss>\n'
    )


def fixture_resources(origin):
    resources = {}
    for name, item in ITEMS.items():
        resources[f"/{name}.xml"] = ("application/rss+xml; charset=utf-8", feed_xml(name, origin).encode(), "no-cache")
        resources[f"/article/{name}"] = ("text/html; charset=utf-8", article_html(name, origin).encode(), "max-age=600")
        resources[f"/image/{name}.png"] = ("image/png", image_png(item["image_rgb"]), "max-age=600")
    outlines = "".join(
        f'<outline type="rss" text={quoteattr(item["feed_title"])} title={quoteattr(item["feed_title"])} '
        f'xmlUrl="{origin}/{name}.xml" htmlUrl="{origin}/article/{name}"/>'
        for name, item in ITEMS.items()
    )
    resources["/sample.opml"] = (
        "text/x-opml; charset=utf-8",
        ('<?xml version="1.0" encoding="UTF-8"?><opml version="2.0"><head>'
         '<title>Brew Mac offline fixtures</title></head><body>' + outlines + '</body></opml>\n').encode(),
        "no-cache",
    )
    manifest = {
        "origin": origin,
        "items": {name: {key: value for key, value in item.items() if key != "paragraphs"} for name, item in ITEMS.items()},
        "resources": {route: {"sha256": sha256(body).hexdigest(), "bytes": len(body), "cache_control": cache}
                      for route, (_, body, cache) in resources.items()},
    }
    resources["/manifest.json"] = ("application/json", json.dumps(manifest, sort_keys=True).encode() + b"\n", "no-store")
    return resources


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, log):
        super().__init__(("127.0.0.1", port), FixtureHandler)
        self.log = log
        self.lock = Lock()
        self.sequence = 0
        self.cutoff_requested = False
        self.resources = fixture_resources(f"http://127.0.0.1:{port}")

    def receipt(self, event, **details):
        with self.lock:
            self.sequence += 1
            record = {"sequence": self.sequence, "event": event, **details}
            with self.log.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, sort_keys=True) + "\n")


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # The structured fixture receipts are the verification record.

    def send_fixture(self, status, content_type, body, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
            self.wfile.flush()
        self.server.receipt("request", method=self.command, path=self.path, status=status,
                            response_bytes=0 if self.command == "HEAD" else len(body),
                            resource_sha256=sha256(body).hexdigest())

    def do_GET(self):
        route = self.path.split("?", 1)[0]
        if route == "/health":
            if self.server.cutoff_requested:
                self.send_fixture(503, "application/json", b'{"online":false}\n')
            else:
                self.send_fixture(200, "application/json", b'{"online":true}\n')
            return
        if self.server.cutoff_requested:
            self.send_fixture(503, "text/plain", b"Fixture cutoff in progress.\n")
            return
        resource = self.server.resources.get(route)
        if resource is not None:
            content_type, body, cache = resource
            self.send_fixture(200, content_type, body, cache)
            return
        self.send_fixture(404, "text/plain", b"Unknown fixture path.\n")

    do_HEAD = do_GET

    def do_POST(self):
        if self.path != "/cutoff":
            self.send_fixture(405, "text/plain", b"Unknown control path.\n")
            return
        self.server.cutoff_requested = True
        try:
            self.send_fixture(200, "application/json", b'{"cutoff":true,"next":"listener closed"}\n')
        finally:
            Thread(target=self.server.shutdown, daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    args.log.parent.mkdir(parents=True, exist_ok=True)
    if args.log.exists():
        parser.error("use a fresh log path for each trial")
    with FixtureServer(args.port, args.log) as fixture:
        fixture.receipt("listener-started", origin=f"http://127.0.0.1:{args.port}")
        try:
            fixture.serve_forever(poll_interval=0.025)
        finally:
            fixture.server_close()
            fixture.receipt("listener-stopped", cutoff_requested=fixture.cutoff_requested)


if __name__ == "__main__":
    main()
