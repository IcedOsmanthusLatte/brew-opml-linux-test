"""Compare native Fluent Reader on two real, private Fever backends in a disposable Ubuntu runner."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from email.utils import format_datetime
from hashlib import md5, sha256
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request
import base64
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


TEMP, READER, OUTPUT = (Path(value).resolve() for value in sys.argv[1:])
CLIENT = Path(__file__).with_name("reader.mjs").resolve()
USER = "syncfixture"
PASSWORD = secrets.token_hex(18)
API_PASSWORD = secrets.token_hex(18)
API_KEY = md5(f"{USER}:{API_PASSWORD}".encode()).hexdigest()
BASIC = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
PREFIX = "brew-fever-" + secrets.token_hex(4)
IMAGES = {
    "FreshRSS": "freshrss/freshrss:1.31.0@sha256:31b0acfcb8e11600aa6ce697ff8d9d7ea620c85d766e5e764f487b433d20d066",
    "Miniflux": "miniflux/miniflux:2.3.6@sha256:80e9be0525e4aa9f73af94eeead7aa95bbbde719539ca0622ff9c344c6c7e4bf",
    "PostgreSQL": "postgres:16.13-alpine@sha256:4e6e670bb069649261c9c18031f0aded7bb249a5b6664ddec29c013a89310d50",
}
NAMES = {"same": "Shared Article", "read": "Desktop Read Article", "control": "Unchanged Article", "online": "Online Control Article"}
LOCAL = build_opener(ProxyHandler({}))


def utc():
    return datetime.now(timezone.utc).isoformat()


def scrub(value):
    for secret in (PASSWORD, API_PASSWORD, API_KEY, BASIC):
        value = value.replace(secret, "[redacted]")
    return value


def docker(*args, check=True, timeout=85):
    result = subprocess.run(["docker", *args], check=False, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]} exit {result.returncode}: {scrub(result.stderr[-900:])}")
    return result.stdout.strip()


def request(url, data=None, *, opener=LOCAL, headers=None, method=None):
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=7) as r:
            return r.read(), r.url
    except HTTPError as error:
        raise RuntimeError(f"{req.get_method()} {urlsplit(url).path}: HTTP {error.code}") from None


def until(description, fn, timeout=35):
    deadline = time.monotonic() + timeout
    outcome = ""
    while time.monotonic() < deadline:
        try:
            if value := fn():
                return value
        except (ValueError, OSError, KeyError, RuntimeError) as error:
            outcome = scrub(str(error))[-220:]
        time.sleep(0.35)
    raise RuntimeError(f"Timeout {description}: {outcome}")


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def server(host, handler):
    srv = ThreadingHTTPServer((host, 0), handler)
    worker = Thread(target=srv.serve_forever, daemon=True)
    worker.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        worker.join(3)


class SilentHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def reply(self, status, payload, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)


def fixture(host):
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    for label, value in (("title", "Brew synthetic synchronization lab"), ("link", host), ("description", "Original synthetic test fixture")):
        ET.SubElement(channel, label).text = value
    published = format_datetime(datetime.now(timezone.utc))
    for short, title in NAMES.items():
        item = ET.SubElement(channel, "item")
        for label, value in (("title", title), ("link", host + f"/articles/{short}"), ("guid", f"urn:brew-fever-fixture:{short}"),
                             ("description", "Synthetic text for one isolated RSS test."), ("pubDate", published)):
            ET.SubElement(item, label).text = value
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


class Form(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {}
        self.feed(html.decode("utf-8"))

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "input" and attrs.get("type") == "hidden" and attrs.get("name"):
            self.fields[attrs["name"]] = attrs.get("value", "")


def post_form(opener, base, path, previous, fields):
    hidden = Form(previous).fields
    if "csrf" not in hidden:
        raise RuntimeError("Miniflux public form did not supply the expected CSRF input")
    return request(base + path, urlencode(hidden | fields).encode(), opener=opener,
                   headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": base, "Referer": base + path})


def fever(endpoint, query="", fields=None):
    body = urlencode({"api_key": API_KEY} | (fields or {})).encode()
    response = json.loads(request(endpoint + "?api" + query, body, headers={"Content-Type": "application/x-www-form-urlencoded"})[0])
    if response.get("auth") != 1:
        raise RuntimeError("Native Fever authentication rejected")
    return response


def backend(stack, family, round_no, seed_url, database):
    name = PREFIX + f"-{family.lower()}-{round_no}"
    hostport = port()
    base = f"http://127.0.0.1:{hostport}"
    stack.callback(docker, "rm", "-fv", name, check=False)
    if family == "FreshRSS":
        docker("run", "-d", "--name", name, "--network", PREFIX, "-p", f"127.0.0.1:{hostport}:80",
               "-e", f"INTERNAL_HOST_ALLOWLIST={urlsplit(seed_url).netloc}",
               "-e", "FRESHRSS_INSTALL=--db-type sqlite --default-user syncfixture --language en --api-enabled",
               "-e", f"FRESHRSS_USER=--user {USER} --password {PASSWORD} --api-password {API_PASSWORD} --no-default-feeds", IMAGES[family])
        endpoint = base + "/api/fever.php"
        until("FreshRSS Fever", lambda: fever(endpoint))
        assert not fever(endpoint, "&feeds")["feeds"]
        opml = TEMP / f"fixture-{round_no}.opml"
        root = ET.Element("opml", version="2.0")
        ET.SubElement(ET.SubElement(root, "body"), "outline", type="rss", text="Synthetic test", xmlUrl=seed_url)
        ET.ElementTree(root).write(opml, encoding="utf-8", xml_declaration=True)
        docker("cp", str(opml), f"{name}:/tmp/fixture.opml")
        docker("exec", "-u", "www-data", "-w", "/var/www/FreshRSS", name, "php", "cli/import-for-user.php", "--user", USER, "--filename", "/tmp/fixture.opml")
        docker("exec", "-u", "www-data", "-w", "/var/www/FreshRSS", name, "php", "cli/actualize-user.php", "--user", USER)
    else:
        dbname = f"lab{round_no}"
        docker("exec", database, "createdb", "-U", USER, dbname)
        docker("run", "-d", "--name", name, "--network", PREFIX, "-p", f"127.0.0.1:{hostport}:8080",
               "-e", f"DATABASE_URL=postgres://{USER}:{PASSWORD}@{database}/{dbname}?sslmode=disable",
               "-e", "RUN_MIGRATIONS=1", "-e", "CREATE_ADMIN=1", "-e", f"ADMIN_USERNAME={USER}", "-e", f"ADMIN_PASSWORD={PASSWORD}",
               "-e", "POLLING_FREQUENCY=3600", "-e", "FETCHER_ALLOW_PRIVATE_NETWORKS=1", "-e", f"BASE_URL={base}", IMAGES[family])
        auth = {"Authorization": "Basic " + BASIC}
        version = until("Miniflux version", lambda: request(base + "/v1/version", headers=auth)[0])
        assert b"2.3.6" in version
        assert not json.loads(request(base + "/v1/feeds", headers=auth)[0])
        browser = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        login, _ = request(base + "/", opener=browser)
        post_form(browser, base, "/login", login, {"username": USER, "password": PASSWORD})
        integrations, _ = request(base + "/integrations", opener=browser)
        post_form(browser, base, "/integration", integrations, {"fever_enabled": "1", "fever_username": USER, "fever_password": API_PASSWORD})
        endpoint = base + "/fever/"
        until("Miniflux Fever", lambda: fever(endpoint))
        assert not fever(endpoint, "&feeds")["feeds"]
        request(base + "/v1/feeds", json.dumps({"feed_url": seed_url}).encode(), headers=auth | {"Content-Type": "application/json"})
    assert len(fever(endpoint, "&feeds")["feeds"]) == 1
    items = until(f"{family} seeded fixture", lambda: fever(endpoint, "&items").get("items"))
    assert {item["title"] for item in items} == set(NAMES.values())
    return endpoint, {key: next(str(x["id"]) for x in items if x["title"] == title) for key, title in NAMES.items()}


def snapshots(endpoint, ids):
    unread = set(fever(endpoint, "&unread_item_ids")["unread_item_ids"].split(","))
    starred = set(fever(endpoint, "&saved_item_ids")["saved_item_ids"].split(","))
    return {key: {"read": number not in unread, "star": number in starred} for key, number in ids.items()}


def control(endpoint, ids, state):
    class FaultSwitch(SilentHandler):
        def do_GET(self):
            try:
                path, _, query = self.path.partition("?")
                if path == "/observe":
                    value = snapshots(endpoint, ids)
                elif path == "/network" and query in {"online", "offline"}:
                    state["online"] = query == "online"
                    value = {"now": query, "events": len(state["records"])}
                elif path == "/events":
                    value = state["records"]
                elif path == "/remote":
                    args = parse_qs(query)
                    item, flag = args["item"][0], args["as"][0]
                    assert flag in {"read", "unread", "saved", "unsaved"}
                    fever(endpoint, fields={"mark": "item", "as": flag, "id": ids[item]})
                    value = snapshots(endpoint, ids)
                else:
                    self.reply(404, b"{}")
                    return
                self.reply(200, json.dumps(value).encode())
            except (AssertionError, ValueError, KeyError, OSError, RuntimeError):
                self.reply(500, b"{}")

        def do_POST(self):
            if not self.path.startswith("/fever?api"):
                self.reply(404, b"{}")
                return
            body = self.rfile.read(min(int(self.headers["Content-Length"]), 16_384))
            flags = parse_qs(body.decode())
            event = {"utc": utc(), "online": state["online"], "query_fields": sorted(parse_qs(urlsplit(self.path).query, keep_blank_values=True)), "write": flags.get("as", [None])[0]}
            number = flags.get("id", [None])[0]
            event["item_alias"] = next((label for label, value in ids.items() if number == value), None)
            state["records"].append(event)
            if not event["online"]:
                self.close_connection = True
                return
            req = Request(endpoint + "?" + urlsplit(self.path).query, body, headers={"Content-Type": "application/x-www-form-urlencoded"})
            try:
                with LOCAL.open(req, timeout=7) as upstream:
                    payload = upstream.read()
                    event["upstream_http"] = upstream.status
                event["upstream_auth"] = json.loads(payload).get("auth")
                event["received_utc"] = utc()
            except (HTTPError, OSError, ValueError) as exc:
                event["upstream_error"] = exc.code if isinstance(exc, HTTPError) else type(exc).__name__
                self.reply(502, b"{}")
                return
            self.reply(200, payload)

    return FaultSwitch


def main():
    OUTPUT.mkdir(exist_ok=True)
    receipt = {"complete": False, "started_utc": utc(), "client": "Fluent Reader 1.3.2 AppImage on Ubuntu 26.04 under Xvfb",
               "client_archive_sha256": "555bd609f4131f5f99e89207eaf65ee93683916acade50320835783f7db4eb4a", "images": IMAGES, "trials": []}
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda image: docker("pull", image, timeout=150), IMAGES.values()))
        with ExitStack() as stack:
            docker("network", "create", PREFIX)
            stack.callback(docker, "network", "rm", PREFIX, check=False)
            ip = docker("network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", PREFIX)
            database = PREFIX + "-postgres"
            docker("run", "-d", "--name", database, "--network", PREFIX, "-e", f"POSTGRES_USER={USER}", "-e", f"POSTGRES_PASSWORD={PASSWORD}", IMAGES["PostgreSQL"])
            stack.callback(docker, "rm", "-fv", database, check=False)
            until("PostgreSQL", lambda: "accepting connections" in docker("exec", database, "pg_isready", "-U", USER, "-h", "127.0.0.1", check=False))

            class Source(SilentHandler):
                def do_GET(self):
                    if self.path == "/fixture.xml":
                        self.reply(200, xml, "application/rss+xml; charset=utf-8")
                    else:
                        self.reply(404, b"Not a fixture feed", "text/plain")

            source = stack.enter_context(server(ip, Source))
            fixture_base = f"http://{ip}:{source.server_port}"
            xml = fixture(fixture_base)
            receipt["fixture_sha256"] = sha256(xml).hexdigest()
            for family in ("FreshRSS", "Miniflux"):
                for round_no in (1, 2):
                    trial = {"family": family, "ordinal": round_no, "started_utc": utc(), "initial_backend_empty": False}
                    receipt["trials"].append(trial)
                    try:
                        with ExitStack() as per_trial:
                            endpoint, ids = backend(per_trial, family, round_no, fixture_base + "/fixture.xml", database)
                            trial["initial_backend_empty"] = True
                            trial["server_seed"] = snapshots(endpoint, ids)
                            trial["protocol"] = "Fever"
                            state = {"online": True, "records": []}
                            route = per_trial.enter_context(server("127.0.0.1", control(endpoint, ids, state)))
                            output = TEMP / f"{family.lower()}-{round_no}.json"
                            env = os.environ | {"FEVER_LAB_URL": f"http://127.0.0.1:{route.server_port}", "FEVER_LAB_USER": USER,
                                                "FEVER_LAB_PASSWORD": API_PASSWORD, "FEVER_LAB_READER": str(READER),
                                                "FEVER_LAB_PROFILE": str(TEMP / f"profile-{family}-{round_no}"), "FEVER_LAB_OUTPUT": str(output),
                                                "FEVER_LAB_DEBUG_PORT": str(port())}
                            result = subprocess.run(["node", str(CLIENT)], env=env, capture_output=True, text=True, timeout=100)
                            if output.exists():
                                trial["client"] = json.loads(output.read_text())
                            trial["native_client_request_count"] = len(state["records"])
                            trial["native_client_requests"] = state["records"]
                            if result.returncode:
                                raise RuntimeError(f"Fluent Reader UI exit {result.returncode}")
                    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired, AssertionError) as err:
                        trial["error"] = scrub(f"{type(err).__name__}: {err}")
                    finally:
                        trial["finished_utc"] = utc()
                        print(f"{family} round {round_no}: {trial.get('error','complete')}", flush=True)
            receipt["complete"] = all(t.get("client", {}).get("complete") for t in receipt["trials"]) and len(receipt["trials"]) == 4
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired, AssertionError) as err:
        receipt["error"] = scrub(f"{type(err).__name__}: {err}")
    finally:
        receipt["finished_utc"] = utc()
        proof = scrub(json.dumps(receipt, indent=2))
        (OUTPUT / "fever-sync.json").write_text(proof + "\n", encoding="utf-8")
        print("FEVER_PROOF " + scrub(json.dumps(receipt, separators=(",", ":"))), flush=True)
        if not receipt["complete"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
