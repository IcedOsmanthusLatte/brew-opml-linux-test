"""Serve two synthetic loopback-only RSS feeds for isolated restore tests."""

import argparse
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import xml.etree.ElementTree as ET


def element(parent, tag, value):
    ET.SubElement(parent, tag).text = value


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/a.xml", "/b.xml"):
            self.send_content("application/rss+xml", self.feed(self.path[1]))
        elif self.path in ("/articles/a-retired", "/articles/a-current",
                           "/articles/b-retired", "/articles/b-current"):
            item_id = self.path.rsplit("/", 1)[1]
            body = f"<!doctype html><title>{item_id}</title><main><p>Brew restore body {item_id}</p></main>"
            self.send_content("text/html; charset=utf-8", body.encode())
        else:
            self.send_error(404)

    def feed(self, feed_id):
        rss = ET.Element("rss", version="2.0")
        channel = ET.SubElement(rss, "channel")
        base_url = self.server.origin
        element(channel, "title", f"Restore Feed {feed_id.upper()}")
        element(channel, "link", base_url + f"/{feed_id}.xml")
        element(channel, "description", "Synthetic RSS restore test feed")
        phase_file = self.server.phase_file
        phase = phase_file.read_text(encoding="utf-8").strip() if phase_file.is_file() else "initial"
        item_suffixes = ("current",) if phase == "current" else ("current", "retired")
        for index, suffix in enumerate(item_suffixes):
            item_id = f"{feed_id}-{suffix}"
            item = ET.SubElement(channel, "item")
            element(item, "title", f"{feed_id.upper()} {suffix}")
            element(item, "link", f"{base_url}/articles/{item_id}")
            ET.SubElement(item, "guid", isPermaLink="false").text = f"brew-restore-{item_id}"
            element(item, "pubDate", format_datetime(self.server.published_at - timedelta(hours=index + 1)))
            element(item, "description", f"Brew restore body {item_id}")
        return ET.tostring(rss, encoding="utf-8", xml_declaration=True)

    def send_content(self, content_type, body):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--phase-file", required=True, type=Path)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--origin")
    options = parser.parse_args()
    if options.bind != "127.0.0.1" and options.bind != "0.0.0.0":
        parser.error("Only the instance's loopback or private container network listener is supported")
    with ThreadingHTTPServer((options.bind, options.port), FixtureHandler) as server:
        server.phase_file = options.phase_file
        server.origin = options.origin or f"http://127.0.0.1:{server.server_port}"
        server.published_at = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        server.serve_forever()


if __name__ == "__main__":
    main()
