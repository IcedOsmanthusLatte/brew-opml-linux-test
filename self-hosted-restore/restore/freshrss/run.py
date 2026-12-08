"""Compare native FreshRSS OPML and SQLite data restores on synthetic RSS."""

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen
import xml.etree.ElementTree as ET


HERE = Path(__file__).resolve().parent
IMAGE = "freshrss/freshrss:1.31.0"
APP = "/var/www/FreshRSS"
USERNAME = "restorelab"
FOLDER = "Brew Restore"
PORT = 19086
URLS = {key: f"http://127.0.0.1:{PORT}/{key}.xml" for key in ("a", "b")}
CURRENT = {"A current", "B current"}
ALL = CURRENT | {"A retired", "B retired"}
SELECTED = {"A retired", "B current"}
PASSWORD = secrets.token_urlsafe(24)


def docker(*args, data=None, check=True, timeout=90):
    result = subprocess.run(
        ["docker", *args], input=data, capture_output=True, timeout=timeout, check=False,
    )
    if check and result.returncode:
        message = (result.stderr + result.stdout).decode(errors="replace")
        message = message.replace(PASSWORD, "[redacted]")
        raise RuntimeError(f"Docker {args[0]} failed ({result.returncode}): {message[:1400]}")
    return result


def native(name, *args, data=None, check=True):
    return docker("exec", "-i", "-u", "www-data", "-w", APP, name, *args, data=data, check=check)


@contextmanager
def instance(name, install=True):
    docker(
        "run", "-d", "--name", name, "--network", "host",
        "--env", f"INTERNAL_HOST_ALLOWLIST=127.0.0.1:{PORT}",
        "--entrypoint", "/bin/sleep", IMAGE, "infinity",
    )
    try:
        # Use the official entrypoint's data preparation without starting a web or cron process.
        docker("exec", "-w", APP, name, "sh", "cli/access-permissions.sh", "--only-userdirs")
        docker("exec", "-w", APP, name, "php", "cli/prepare.php")
        docker("exec", "-w", APP, name, "sh", "cli/access-permissions.sh", "--only-userdirs")
        docker("cp", str(HERE / "state.php"), f"{name}:/tmp/brew-state.php")
        if install:
            native(
                name, "php", "cli/do-install.php", "--db-type", "sqlite",
                "--auth-type", "form", "--default-user", USERNAME,
                "--base-url", "http://127.0.0.1:19087", "--language", "en",
            )
            native(
                name, "php", "cli/create-user.php", "--user", USERNAME,
                "--password", PASSWORD, "--no-default-feeds",
            )
        yield name
    finally:
        docker("rm", "-fv", name, check=False)


def snapshot(name, *flags):
    result = native(name, "php", "/tmp/brew-state.php", *flags)
    state = json.loads(result.stdout)
    state["feeds"].sort(key=lambda item: item["url"])
    state["items"].sort(key=lambda item: item["title"])
    return state


def opml_fixture():
    root = ET.Element("opml", version="2.0")
    folder = ET.SubElement(ET.SubElement(root, "body"), "outline", text=FOLDER, title=FOLDER)
    for key, url in URLS.items():
        title = f"Restore Feed {key.upper()}"
        ET.SubElement(folder, "outline", text=title, title=title, type="rss", xmlUrl=url, htmlUrl=url)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def import_opml(name, opml):
    native(name, "sh", "-c", "cat > /tmp/brew-restore.opml", data=opml)
    native(name, "php", "cli/import-for-user.php", "--user", USERNAME,
           "--filename", "/tmp/brew-restore.opml")


def count_requests(fixture_log, url):
    path = url.rsplit("/", 1)[-1]
    return fixture_log.read_text(encoding="utf-8").count(f'"GET /{path} HTTP/')


def refresh(name, fixture_log):
    results = []
    for feed in snapshot(name)["feeds"]:
        previous_requests = count_requests(fixture_log, feed["url"])
        result = native(
            name, "php", "cli/actualize-user.php", "--user", USERNAME,
            "--feed-id", str(feed["id"]), check=False,
        )
        results.append({
            "url": feed["url"],
            "code": result.returncode,
            "fixture_requests": count_requests(fixture_log, feed["url"]) - previous_requests,
            "stdout": result.stdout.decode(errors="replace").strip()[:450],
            "stderr": result.stderr.decode(errors="replace").strip()[:450],
        })
    return results


def live_fixture_titles():
    items = {}
    for url in URLS.values():
        with urlopen(url, timeout=5) as response:
            feed = ET.fromstring(response.read())
        for entry in feed.findall("./channel/item"):
            items[entry.findtext("title")] = entry.findtext("description")
    return items


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_round(number, nonce, temporary, output, fixture_log):
    phase = temporary / "phase.txt"
    phase.write_text("initial", encoding="utf-8")
    tag = f"brew-fresh-{nonce}-{number}"
    receipt = {"round": number, "fixture_initial": live_fixture_titles()}
    receipt_file = output / f"freshrss-round-{number}.json"
    try:
        with instance(f"{tag}-source") as source:
            receipt["source_blank"] = snapshot(source)
            import_opml(source, opml_fixture())
            receipt["source_refresh"] = refresh(source, fixture_log)
            receipt["source_before_backup"] = snapshot(source, "--set-fixture-state")
            opml = native(source, "php", "cli/export-opml-for-user.php", "--user", USERNAME).stdout
            ET.fromstring(opml)
            (output / f"freshrss-round-{number}.opml").write_bytes(opml)
            # CLI-only container has no web or scheduled worker to write during the snapshot.
            # FreshRSS documents that cache can be rebuilt. Leaving it out makes the first refresh a network read.
            data_archive = docker(
                "exec", source, "tar", "--exclude=data/cache", "-C", APP, "-cf", "-", "data",
            ).stdout
            receipt["data_backup"] = {
                "bytes": len(data_archive),
                "sha256": sha256(data_archive).hexdigest(),
                "excluded_rebuildable_cache": "data/cache",
            }

        phase.write_text("current", encoding="utf-8")
        receipt["fixture_current"] = live_fixture_titles()

        with instance(f"{tag}-opml") as opml_target:
            receipt["opml_blank"] = snapshot(opml_target)
            import_opml(opml_target, opml)
            receipt["opml_before_explicit_refresh"] = snapshot(opml_target)
            receipt["opml_refresh"] = refresh(opml_target, fixture_log)
            receipt["opml_after_refresh"] = snapshot(opml_target)

        with instance(f"{tag}-data", install=False) as data_target:
            # The fresh image has no lab user or database before the archive is extracted.
            blank = docker("exec", data_target, "test", "!", "-d", f"{APP}/data/users/{USERNAME}")
            receipt["new_data_volume_had_no_lab_user"] = blank.returncode == 0
            docker("exec", "-i", data_target, "tar", "-C", APP, "-xf", "-", data=data_archive)
            del data_archive
            receipt["data_before_refresh"] = snapshot(data_target)
            receipt["data_refresh"] = refresh(data_target, fixture_log)
            receipt["data_after_refresh"] = snapshot(data_target)

        receipt["checks"] = checks(receipt, opml)
        return all(receipt["checks"].values())
    finally:
        save(receipt_file, receipt)


def expected_body(title):
    return f"Brew restore body {title.lower().replace(' ', '-')}"


def check_store(store, titles, selection):
    if {item["title"] for item in store["items"]} != titles or len(store["items"]) != len(titles):
        return False
    expected_paths = {(url, FOLDER, f"Restore Feed {key.upper()}") for key, url in URLS.items()}
    if {(feed["url"], feed["folder"], feed["title"]) for feed in store["feeds"]} != expected_paths:
        return False
    return all(
        item["body"] == expected_body(item["title"]) and
        item["read"] == (item["title"] in selection) and
        item["starred"] == (item["title"] in selection)
        for item in store["items"]
    )


def refresh_confirmed(results):
    return len(results) == 2 and all(
        re.search(r"\bactualized 1 feeds\b", item["stdout"]) and item["code"] == 0 and
        item["fixture_requests"] >= 1
        for item in results
    )


def checks(receipt, opml):
    return {
        "pinned_version": all(
            state["version"].split("-")[0] == "1.31.0"
            for state in (receipt["source_blank"], receipt["opml_blank"], receipt["data_before_refresh"])
        ),
        "blank_source_and_opml_destination": all(
            not state["items"] and not state["feeds"]
            for state in (receipt["source_blank"], receipt["opml_blank"])
        ),
        "blank_data_destination": receipt["new_data_volume_had_no_lab_user"],
        "fixture_retired_items_removed": (
            receipt["fixture_initial"] == {title: expected_body(title) for title in ALL} and
            receipt["fixture_current"] == {title: expected_body(title) for title in CURRENT}
        ),
        "source_store": check_store(receipt["source_before_backup"], ALL, SELECTED),
        "opml_contains_both_subscriptions_in_folder": {
            child.attrib.get("xmlUrl")
            for parent in ET.fromstring(opml).findall("./body/outline")
            if parent.attrib.get("text") == FOLDER
            for child in parent.findall("outline")
        } == set(URLS.values()),
        "opml_after_refresh": check_store(receipt["opml_after_refresh"], CURRENT, set()),
        "full_before_refresh": check_store(receipt["data_before_refresh"], ALL, SELECTED),
        "full_after_refresh": check_store(receipt["data_after_refresh"], ALL, SELECTED),
        "individually_refreshed_both_destinations": all(
            refresh_confirmed(receipt[key]) for key in ("opml_refresh", "data_refresh")
        ),
    }


def main():
    output = Path(sys.argv[1]).resolve()
    output.mkdir(parents=True, exist_ok=True)
    result = docker("pull", IMAGE, timeout=180)
    print(result.stdout.decode(errors="replace").strip(), flush=True)
    digest = docker("image", "inspect", "--format", "{{json .RepoDigests}}", IMAGE)
    outcome = {"image": IMAGE, "digests": json.loads(digest.stdout), "rounds": {}}
    with tempfile.TemporaryDirectory(prefix="brew-fresh-restore-") as scratch:
        temporary = Path(scratch)
        fixture_log = temporary / "fixture-access.log"
        with fixture_log.open("wb") as access_log:
            fixture = subprocess.Popen(
                [sys.executable, str(HERE.parent / "fixtures" / "serve.py"),
                 "--port", str(PORT), "--phase-file", str(temporary / "phase.txt")],
                stdout=subprocess.DEVNULL, stderr=access_log,
            )
        try:
            for _ in range(40):
                if fixture.poll() is not None:
                    raise RuntimeError("Fixture server exited before testing")
                try:
                    live_fixture_titles()
                    break
                except OSError:
                    time.sleep(0.2)
            else:
                raise RuntimeError("Fixture server did not start")

            nonce = secrets.token_hex(4)
            for number in (1, 2):
                try:
                    outcome["rounds"][str(number)] = run_round(number, nonce, temporary, output, fixture_log)
                except Exception as exc:
                    message = str(exc).replace(PASSWORD, "[redacted]")
                    outcome["rounds"][str(number)] = {"error": message}
                print(f"FreshRSS independent round {number}: {outcome['rounds'][str(number)]}", flush=True)
        finally:
            fixture.terminate()
            fixture.wait(timeout=10)
            save(output / "freshrss-summary.json", outcome)
    return 0 if list(outcome["rounds"].values()) == [True, True] else 1


if __name__ == "__main__":
    sys.exit(main())

