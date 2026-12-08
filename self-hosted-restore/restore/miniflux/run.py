"""Compare native OPML import and PostgreSQL backup restore in Miniflux 2.3.6."""

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener


VERSION = "2.3.6"
APP_IMAGE = f"miniflux/miniflux:{VERSION}"
PG_IMAGE = "postgres:16.13-alpine"
FIXTURE_IMAGE = "python:3.12-alpine"
GROUP = "Brew Restore"
USER = "brew_restore"
SOURCE_KEYS = ("a", "b")
FIXTURE_PORT = int(os.environ.get("BREW_RESTORE_FIXTURE_PORT", "19086"))
FIXTURE_HOST = "brew-restore-fixture.test"
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "serve.py"
HTTP = build_opener(ProxyHandler({}))
TITLE_STATE = {
    "A retired": ("read", True, "Brew restore body a-retired"),
    "A current": ("unread", False, "Brew restore body a-current"),
    "B retired": ("unread", False, "Brew restore body b-retired"),
    "B current": ("read", True, "Brew restore body b-current"),
}
CURRENT = {"A current", "B current"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def digest(body):
    return hashlib.sha256(body).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def fetch(url, method="GET", data=None, headers=None):
    request = Request(url, data=data, headers=headers or {}, method=method)
    with HTTP.open(request, timeout=15) as response:
        return response.status, response.read()


def await_ready(check):
    failure = None
    for _ in range(45):
        try:
            value = check()
            if value:
                return value
        except (OSError, RuntimeError) as error:
            failure = error
        time.sleep(1)
    raise RuntimeError(f"Readiness check expired: {failure}")


def docker(*args, data=None, check=True, redact=""):
    result = subprocess.run(
        ["docker", *args], input=data, capture_output=True, timeout=150, check=False,
    )
    if result.returncode and check:
        error = result.stderr.decode(errors="replace")
        if redact:
            error = error.replace(redact, "[redacted]")
        raise RuntimeError(f"Docker {args[0]} failed: {error[:1400]}")
    return result.stdout if check else result


def image_reference(tag):
    docker("pull", tag)
    result = docker("image", "inspect", tag, "--format", "{{json .RepoDigests}}")
    return json.loads(result)[0]


def host_port(name, internal):
    return int(docker("port", name, f"{internal}/tcp").decode().strip().rsplit(":", 1)[-1])


def seed_opml(urls):
    root = ET.Element("opml", version="2.0")
    group = ET.SubElement(ET.SubElement(root, "body"), "outline", text=GROUP, title=GROUP)
    for key, url in urls.items():
        ET.SubElement(group, "outline", type="rss", text=key.upper(), title=key.upper(), xmlUrl=url)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def exported_outline(opml):
    records = {}

    def read(parent, groups):
        for child in parent.findall("outline"):
            url = child.get("xmlUrl")
            if url:
                require(url not in records, f"Duplicate OPML URL {url}")
                records[url] = groups
            else:
                read(child, groups + [child.get("title") or child.get("text")])

    body = ET.fromstring(opml).find("body")
    require(body is not None, "OPML missing body")
    read(body, [])
    return records


def source_window(urls, probe_origin):
    records = {}
    for key, url in urls.items():
        status, body = fetch(f"{probe_origin}/{key}.xml")
        root = ET.fromstring(body)
        items = []
        for item in root.findall("./channel/item"):
            items.append({
                "guid": item.findtext("guid"),
                "title": item.findtext("title"),
                "body": item.findtext("description"),
            })
        require(items, f"{url} has no RSS items")
        require(status == 200, f"{url} did not return 200")
        records[key] = {"url": url, "status": status, "sha256": digest(body), "items": items}
    return records


class Trial:
    def __init__(self, cleanup, images, round_number):
        self.cleanup = cleanup
        self.images = images
        self.names = []
        self.prefix = f"brew-restore-{round_number}-{secrets.token_hex(4)}"
        self.network = f"{self.prefix}-net"
        self.db_name = f"{self.prefix}-db"
        self.fixture_name = f"{self.prefix}-fixture"
        self.password = secrets.token_urlsafe(24)
        self.auth = "Basic " + base64.b64encode(f"{USER}:{self.password}".encode()).decode()
        docker("network", "create", self.network)
        cleanup.callback(docker, "network", "rm", self.network, check=False)
        self.track(
            self.db_name, "-e", f"POSTGRES_USER={USER}",
            "-e", f"POSTGRES_PASSWORD={self.password}", self.images["postgres"],
        )
        self.wait_for_container(self.db_name, self.database_ready)

    def track(self, name, *args):
        docker("run", "-d", "--network", self.network, "--name", name, *args, redact=self.password)
        self.names.append(name)
        self.cleanup.callback(docker, "rm", "-fv", name, check=False)

    def database_ready(self):
        return docker("exec", self.db_name, "pg_isready", "-h", "127.0.0.1", "-U", USER).decode()

    def fixture(self, marker):
        origin = f"http://{FIXTURE_HOST}:{FIXTURE_PORT}"
        self.track(
            self.fixture_name, "--network-alias", FIXTURE_HOST, "-p", f"127.0.0.1::{FIXTURE_PORT}",
            "-v", f"{marker.parent}:/fixture-state:ro", "-v", f"{FIXTURE}:/fixture-server.py:ro",
            self.images["fixture"], "python", "-u", "/fixture-server.py", "--port", str(FIXTURE_PORT),
            "--phase-file", f"/fixture-state/{marker.name}", "--bind", "0.0.0.0", "--origin", origin,
        )
        urls = {key: f"{origin}/{key}.xml" for key in SOURCE_KEYS}
        probe = f"http://127.0.0.1:{host_port(self.fixture_name, FIXTURE_PORT)}"
        return urls, probe

    def fixture_log(self):
        logs = docker("logs", self.fixture_name, check=False)
        return b"\n".join([logs.stdout, logs.stderr])

    def wait_for_container(self, name, probe):
        try:
            return await_ready(probe)
        except RuntimeError as error:
            state = docker("inspect", "--format", "{{json .State}}", name, check=False)
            logs = docker("logs", "--tail", "30", name, check=False)
            report = b"\n".join([state.stdout, logs.stdout, logs.stderr]).decode(errors="replace")
            report = report.replace(self.password, "[redacted]")
            raise RuntimeError(f"{error}; {name} startup diagnostics:\n{report[:3500]}") from None

    def psql(self, database, *args, data=None):
        return docker(
            "exec", "-i", self.db_name, "psql", "--no-psqlrc",
            "--set", "ON_ERROR_STOP=1", "-U", USER, "-d", database, *args,
            data=data, redact=self.password,
        )

    def setup_database(self, database):
        docker("exec", self.db_name, "createdb", "-U", USER, database, redact=self.password)
        tables = self.psql(database, "-Atc", "SELECT count(*) FROM pg_tables WHERE schemaname='public'")
        require(tables.strip() == b"0", f"New {database} database is not empty")
        return 0

    def dump(self):
        return docker(
            "exec", self.db_name, "pg_dump", "--no-owner", "--no-privileges", "-U", USER, "origin",
            redact=self.password,
        )

    def open(self, database, initialize):
        flags = [
            "-e", f"DATABASE_URL=postgres://{USER}:{self.password}@{self.db_name}/{database}?sslmode=disable",
            "-p", "127.0.0.1::8080", "-e", "POLLING_FREQUENCY=3600", "-e", "FETCHER_ALLOW_PRIVATE_NETWORKS=1",
            "-e", "FORCE_REFRESH_INTERVAL=0",
        ]
        if initialize:
            flags.extend([
                "-e", "RUN_MIGRATIONS=1", "-e", "CREATE_ADMIN=1", "-e", f"ADMIN_USERNAME={USER}",
                "-e", f"ADMIN_PASSWORD={self.password}",
            ])
        name = f"{self.prefix}-{database}"
        self.track(name, *flags, self.images["app"])
        base = f"http://127.0.0.1:{host_port(name, 8080)}"
        app = Reader(base, self.auth)
        app.version = self.wait_for_container(name, lambda: app.request("GET", "/v1/version"))
        if isinstance(app.version, dict):
            app.version = app.version["version"]
        require(app.version == VERSION, f"Unexpected Miniflux version {app.version}")
        return app


class Reader:
    def __init__(self, base, auth):
        self.base = base
        self.auth = auth
        self.version = None

    def request(self, method, route, payload=None, payload_type="application/json", raw=False):
        headers = {"Authorization": self.auth}
        if payload is not None:
            headers["Content-Type"] = payload_type
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode()
        status, body = fetch(self.base + route, method=method, data=payload, headers=headers)
        if raw:
            return body
        if not body:
            return {"status": status}
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return body.decode().strip()

    def readback(self):
        feeds = self.request("GET", "/v1/feeds") or []
        categories = self.request("GET", "/v1/categories") or []
        entries = self.request("GET", "/v1/entries?limit=100")
        return {
            "version": self.version,
            "categories": sorted(category["title"] for category in categories),
            "feeds": {
                feed["feed_url"]: {
                    "id": feed["id"], "category": feed["category"]["title"],
                    "checked_at": feed["checked_at"], "errors": feed["parsing_error_count"],
                    "error_message": feed.get("parsing_error_message"),
                } for feed in feeds
            },
            "entries": {
                row["title"]: {
                    "id": row["id"], "url": row["url"], "status": row["status"],
                    "starred": row["starred"], "body": row["content"],
                    "body_sha256": digest(row["content"].encode()),
                } for row in (entries["entries"] or [])
            },
            "entry_count": entries["total"],
        }

    def restore_opml(self, data):
        return self.request("POST", "/v1/import", data, "application/xml")

    def refresh(self, readback):
        return {
            url: self.request("PUT", f"/v1/feeds/{item['id']}/refresh?force=true")
            for url, item in readback["feeds"].items()
        }

    def set_states(self, entries):
        for title, (status, starred, _) in TITLE_STATE.items():
            item = entries[title]
            if item["status"] != status:
                self.request("PUT", "/v1/entries", {"entry_ids": [item["id"]], "status": status})
            if item["starred"] != starred:
                self.request("PUT", f"/v1/entries/{item['id']}/bookmark")


def source_expectations(window, titles):
    observed = {item["title"] for feed in window.values() for item in feed["items"]}
    require(observed == titles, f"Unexpected fixture window {sorted(observed)}")
    for feed in window.values():
        for item in feed["items"]:
            require(item["guid"] and TITLE_STATE[item["title"]][2] in (item["body"] or ""),
                    f"Fixture GUID or body missing for {item['title']}")


def check_library(label, snapshot, urls, titles, preserved):
    require(set(snapshot["feeds"]) == set(urls.values()), f"{label}: feed addresses differ")
    require(GROUP in snapshot["categories"], f"{label}: category missing")
    require(all(feed["category"] == GROUP and feed["errors"] == 0 for feed in snapshot["feeds"].values()),
            f"{label}: category membership or refresh errors differ: {snapshot['feeds']}")
    require(snapshot["entry_count"] == len(titles) and set(snapshot["entries"]) == titles,
            f"{label}: titles differ: {sorted(snapshot['entries'])}")
    for title, item in snapshot["entries"].items():
        status, starred, marker = TITLE_STATE[title]
        expected = (status, starred) if preserved else ("unread", False)
        require(marker in item["body"], f"{label}: body missing for {title}")
        require((item["status"], item["starred"]) == expected, f"{label}: status differs for {title}")


def refresh_with_evidence(reader, state, fixture_log):
    log_before = len(fixture_log().splitlines())
    response = reader.refresh(state)
    received = fixture_log().decode(errors="replace").splitlines()[log_before:]
    requests = {}
    for key in SOURCE_KEYS:
        successes = [line for line in received if re.search(rf'"GET /{key}\.xml HTTP/[^"]+" 200 ', line)]
        require(successes, f"Miniflux refresh of {key}.xml has no HTTP 200 in fixture log")
        requests[key] = successes
    require(len(response) == 2 and all(item["status"] == 204 for item in response.values()),
            f"Refresh API did not confirm both feeds: {response}")
    return {"api_responses": response, "fixture_requests": requests}


def trial_round(round_number, images, output):
    directory = output / f"round-{round_number}"
    directory.mkdir()
    result = {"round": round_number, "passed": False, "database_public_tables_at_creation": {},
              "source_windows": {}, "app_snapshots": {}, "native_actions": {}}
    trial = None
    try:
        with tempfile.TemporaryDirectory(prefix="brew-miniflux-restore-") as temporary, ExitStack() as cleanup:
            marker = Path(temporary) / "phase.txt"
            marker.write_text("initial", encoding="utf-8")
            trial = Trial(cleanup, images, round_number)
            urls, probe = trial.fixture(marker)
            cleanup.callback(lambda: (directory / "fixture.log").write_bytes(trial.fixture_log()))
            initial = trial.wait_for_container(trial.fixture_name, lambda: source_window(urls, probe))
            source_expectations(initial, set(TITLE_STATE))
            result["source_windows"]["initial"] = initial

            result["database_public_tables_at_creation"]["origin"] = trial.setup_database("origin")
            origin = trial.open("origin", initialize=True)
            empty = origin.readback()
            require(not empty["feeds"] and empty["entry_count"] == 0, "Fresh source app is not empty")
            result["app_snapshots"]["origin_empty"] = empty
            result["native_actions"]["seed_opml_import"] = origin.restore_opml(seed_opml(urls))
            result["native_actions"]["origin_initial_refresh"] = refresh_with_evidence(origin, origin.readback(), trial.fixture_log)
            initial_entries = origin.readback()
            check_library("origin initial", initial_entries, urls, set(TITLE_STATE), preserved=False)
            origin.set_states(initial_entries["entries"])
            baseline = origin.readback()
            check_library("origin baseline", baseline, urls, set(TITLE_STATE), preserved=True)
            result["app_snapshots"]["backup_baseline"] = baseline

            opml = origin.request("GET", "/v1/export", raw=True)
            require(exported_outline(opml) == {url: [GROUP] for url in urls.values()}, "Native OPML export differs")
            (directory / "native-export.opml").write_bytes(opml)
            sql = trial.dump()
            require(len(sql) > 1024 and b"PostgreSQL database dump" in sql, "Database dump was empty")
            result["backup_receipt"] = {
                "opml_sha256": digest(opml), "opml_bytes": len(opml), "opml_paths": exported_outline(opml),
                "sql_sha256": digest(sql), "sql_bytes": len(sql), "sql_stored_in_artifact": False,
                "sql_commands": ["pg_dump --no-owner --no-privileges", "psql ON_ERROR_STOP=1"],
            }

            staged_marker = marker.with_suffix(".next")
            staged_marker.write_text("current", encoding="utf-8")
            staged_marker.replace(marker)
            current = source_window(urls, probe)
            source_expectations(current, CURRENT)
            result["source_windows"]["current"] = current
            for key in urls:
                source_by_guid = {item["guid"]: item for item in initial[key]["items"]}
                require(all(item == source_by_guid.get(item["guid"]) for item in current[key]["items"]),
                        "Current item changed while retired entries were removed")

            result["database_public_tables_at_creation"]["opml"] = trial.setup_database("opml")
            opml_app = trial.open("opml", initialize=True)
            discarded = opml_app.readback()
            require(not discarded["feeds"] and discarded["entry_count"] == 0, "OPML target is not fresh")
            result["app_snapshots"]["opml_empty"] = discarded
            result["native_actions"]["destination_opml_import"] = opml_app.restore_opml(opml)
            imported = opml_app.readback()
            result["native_actions"]["destination_opml_refresh"] = refresh_with_evidence(opml_app, imported, trial.fixture_log)
            opml_after = opml_app.readback()
            result["app_snapshots"]["opml_after_refresh"] = opml_after
            check_library("OPML", opml_after, urls, CURRENT, preserved=False)

            result["database_public_tables_at_creation"]["full"] = trial.setup_database("full")
            trial.psql("full", data=sql)
            result["native_actions"]["postgres_restore"] = {"status": "psql_exit_0"}
            full_app = trial.open("full", initialize=False)
            full_before = full_app.readback()
            check_library("database restore before refresh", full_before, urls, set(TITLE_STATE), preserved=True)
            result["app_snapshots"]["database_before_refresh"] = full_before
            result["native_actions"]["destination_database_refresh"] = refresh_with_evidence(full_app, full_before, trial.fixture_log)
            full_after = full_app.readback()
            result["app_snapshots"]["database_after_refresh"] = full_after
            check_library("database restore after refresh", full_after, urls, set(TITLE_STATE), preserved=True)
            for title, item in full_after["entries"].items():
                require(item["body_sha256"] == baseline["entries"][title]["body_sha256"],
                        f"Full restored body changed for {title}")
            require(all(item["body_sha256"] == baseline["entries"][title]["body_sha256"]
                        for title, item in opml_after["entries"].items()), "OPML re-fetched a different current body")
            result["passed"] = True
    finally:
        if trial:
            result["temporary_containers_removed"] = all(
                docker("container", "inspect", name, check=False).returncode != 0 for name in trial.names
            )
            result["temporary_network_removed"] = docker("network", "inspect", trial.network, check=False).returncode != 0
        write_json(directory / "receipt.json", result)
    require(result["temporary_containers_removed"] and result["temporary_network_removed"],
            "Run-owned containers or network remain")
    print(f"Round {round_number}: OPML re-read 2 current entries, PostgreSQL preserved all 4", flush=True)
    return result


def main():
    output = Path(sys.argv[1]).resolve()
    output.mkdir(parents=True, exist_ok=True)
    require(FIXTURE.is_file(), f"Fixture server missing: {FIXTURE}")
    require(sys.platform.startswith("linux"), "Run on the Linux-hosted test runner")
    require(os.environ.get("GITHUB_ACTIONS") == "true", "Run in the approved disposable GitHub Actions job")
    images = {"app": image_reference(APP_IMAGE), "postgres": image_reference(PG_IMAGE),
              "fixture": image_reference(FIXTURE_IMAGE)}
    report = {"platform": os.environ.get("ImageOS"), "runner_image": os.environ.get("ImageVersion"),
              "application": "Miniflux", "version": VERSION, "images": images, "rounds": []}
    try:
        for number in range(1, 3):
            report["rounds"].append(trial_round(number, images, output))
        report["passed"] = all(item["passed"] and item["temporary_containers_removed"] for item in report["rounds"])
    finally:
        report["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
        write_json(output / "miniflux.json", report)


if __name__ == "__main__":
    main()
