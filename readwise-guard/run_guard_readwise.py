#!/usr/bin/env python3
"""Exercise genuine RSS Guard 5.3.0 native menus on an isolated Linux display."""

import argparse
from contextlib import closing
from hashlib import sha256
from html.parser import HTMLParser
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time
import unicodedata
from urllib.parse import urlsplit
from xml.etree import ElementTree as XML

import guard
import pyatspi


TITLE_CELLS = {"table cell", "tree item", "table row", "list item"}
TABLE_ROLES = {"tree", "table", "tree table"}


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.ignore_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript"}:
            self.ignore_depth += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript"} and self.ignore_depth:
            self.ignore_depth -= 1

    def handle_data(self, data):
        if not self.ignore_depth:
            self.parts.append(data)


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).split())


def plain_article(html):
    parser = ArticleText()
    parser.feed(html or "")
    return normalize(" ".join(parser.parts))


def file_sha(path):
    return sha256(path.read_bytes()).hexdigest()


def inspect_opml(path):
    root = XML.parse(path).getroot()
    body = root.find("body")
    if root.tag != "opml" or body is None:
        raise ValueError("Invalid OPML")
    feeds = []

    def walk(node, path=()):
        for child in node.findall("outline"):
            name = child.get("text") or child.get("title") or ""
            url = child.get("xmlUrl")
            if url:
                feeds.append({"name": name, "url": url, "path": list(path),
                              "opml_category_attribute": child.get("category")})
            else:
                walk(child, (*path, name))

    walk(body)
    return feeds


def accepted_url(value):
    url = urlsplit(value)
    host = url.hostname or ""
    if url.scheme not in {"https", "http"} or not host or url.username or url.password:
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".local", ".internal", ".localhost"))


def comparable(rows):
    return sorted((r["url"], r["name"], tuple(r["path"])) for r in rows)


def destination_state(db_path):
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        counts = {k.lower(): db.execute(f"SELECT count(*) FROM {k}").fetchone()[0]
                  for k in ("Feeds", "Categories", "Messages")}
        categories = {
            row["id"]: row for row in db.execute("SELECT id, parent_id, title, account_id FROM Categories")
        }
        subscriptions = []
        articles = {}
        for feed in db.execute("SELECT id, title, source, category, account_id FROM Feeds ORDER BY id"):
            path = []
            category_id = feed["category"]
            visited = set()
            while category_id and category_id > 0:
                if category_id in visited:
                    raise RuntimeError("Cycle in native category path")
                visited.add(category_id)
                category = categories[category_id]
                if category["account_id"] != feed["account_id"]:
                    raise RuntimeError("Native category belongs to another account")
                path.insert(0, category["title"])
                category_id = category["parent_id"]
            url = feed["source"]
            subscriptions.append({"url": url, "name": feed["title"], "path": path})
            rows = db.execute(
                "SELECT id, title, url, contents FROM Messages WHERE feed=? AND account_id=? AND is_deleted=0 "
                "ORDER BY date_created DESC, id DESC", (feed["id"], feed["account_id"])
            )
            articles[url] = [dict(row) for row in rows]
    return counts, subscriptions, articles


def import_native(input_path, proof):
    stage = guard.find("Import feeds", {"dialog", "frame"})
    option = guard.find("Do not fetch titles", {"check box", "toggle button"}, root=stage, enabled=False)

    def metadata_enabled():
        return option.getState().contains(pyatspi.STATE_ENABLED)

    initial = metadata_enabled()
    guard.disable_online_metadata(stage)
    current = metadata_enabled()
    if current:
        raise RuntimeError("Import title/URL preservation test requires online metadata off")
    guard.click(guard.find("Select file", guard.BUTTONS, root=stage))
    guard.choose_file("Select file for feeds import", input_path, "Open")
    guard.click(guard.find("Import from file", guard.BUTTONS, root=stage))
    status = guard.find([guard.IMPORT_SUCCESS, guard.IMPORT_WARNING], root=stage).name
    guard.capture(proof, "import")
    guard.click(guard.find("Close", guard.BUTTONS, root=stage))
    return {"reported_status": status, "metadata_initially_enabled": initial, "metadata_enabled_at_import": current}


def find_feed_tree():
    for tree in guard.hits(roles={"tree"}):
        if guard.hits(guard.ACCOUNT, TITLE_CELLS, root=tree):
            return tree
    return None


def choose_feed(subscription):
    tree = guard.wait_for("Could not identify the subscription tree", find_feed_tree)
    for category in subscription["path"]:
        cells = guard.hits(category, TITLE_CELLS, root=tree, only_enabled=True)
        if len(cells) == 1:
            guard.click(cells[0])
            guard.xdo("key", "--clearmodifiers", "Right")
    return guard.find(subscription["name"], TITLE_CELLS, root=tree, seconds=8)


def available_headers(node):
    return [child.name for child in node
            if child and child.getRoleName() == "table column header"]


def find_article_list():
    for node in guard.hits(roles=TABLE_ROLES):
        headers = set(map(guard.normalized, available_headers(node)))
        if {"title", "published", "contents"} <= headers:
            return node
    return None


def article_cells(view, expected_by_title):
    """Return matching visible cells in on-screen display order."""
    matches = []
    for cell in guard.hits(roles=TITLE_CELLS, root=view):
        if guard.normalized(cell.name) in expected_by_title:
            try:
                rect = guard.bounds(cell)
                matches.append((rect.y, rect.x, cell))
            except RuntimeError:
                continue
    return sorted(matches, key=lambda row: row[:2])


def first_visible_article(view, expected_by_title):
    try:
        table = view.queryTable()
        if table.nRows and table.nColumns > 1:
            for index in range(table.nColumns):
                head = table.getColumnHeader(index)
                if head and guard.normalized(head.name) == "title":
                    cell = table.getAccessibleAt(0, index)
                    if cell and guard.normalized(cell.name) in expected_by_title:
                        guard.bounds(cell)
                        return cell
    except Exception:
        pass
    matches = article_cells(view, expected_by_title)
    return matches[0][2] if matches else None


def selected_article_text(expected):
    # Prefer two separated substantive windows over article title or chrome.
    words = re.findall(r"[^\W_]+", plain_article(expected).casefold())
    if len(words) < 5:
        return None
    length = min(11, len(words))
    samples = [" ".join(words[i:i+length]) for i in {0, max(0, (len(words)-length)//2), len(words)-length}]
    if all(len(sample) < 25 for sample in samples):
        return None
    for node in guard.hits(roles={"text", "document text", "document web", "paragraph"}):
        try:
            text = normalize(node.queryText().getText(0, -1))
        except Exception:
            continue
        text_words = " ".join(re.findall(r"[^\W_]+", text.casefold()))
        if text and any(sample in text_words for sample in samples if len(sample) >= 25):
            return {"body_characters": len(text), "body_sha256": sha256(text.encode()).hexdigest(),
                    "matched_storage_text": True, "accessibility_role": node.getRoleName()}
    return None


def read_first(subscription, articles, proof, index):
    evidence = {"source": subscription["url"], "stored_item_count": len(articles), "body_rendered": False}
    screenshot = f"article-{index}"
    try:
        feed_cell = choose_feed(subscription)
        evidence["selected_feed_display_name"] = feed_cell.name
        evidence["selected_feed_accessibility_role"] = feed_cell.getRoleName()
        guard.click(feed_cell)
        view = guard.wait_for("Could not identify the Qt article list by its column headers", find_article_list)
        evidence["article_list_role"] = view.getRoleName()
        evidence["article_list_headers"] = available_headers(view)
        # RSS Guard's own shortcut focuses the article list before its native Home navigation.
        guard.xdo("key", "--clearmodifiers", "ctrl+2")
        guard.xdo("key", "--clearmodifiers", "Home")
        expected_by_title = {guard.normalized(row["title"]): row for row in articles}
        node = guard.wait_for("The first visible title was not found in this feed",
                              lambda: first_visible_article(view, expected_by_title), seconds=10)
        chosen = expected_by_title[guard.normalized(node.name)]
        evidence.update({"selected_first_visible_title": node.name, "stored_item_title": chosen["title"],
                         "stored_item_url": chosen["url"]})
        guard.click(node)
        try:
            rendered = guard.wait_for("Article pane did not match stored item content",
                                      lambda: selected_article_text(chosen["contents"]), seconds=4)
        except TimeoutError:
            guard.xdo("key", "--clearmodifiers", "ctrl+3")
            try:
                rendered = guard.wait_for("Focused article pane did not expose stored item content",
                                          lambda: selected_article_text(chosen["contents"]), seconds=4)
            except TimeoutError:
                rendered = None
        evidence["body_rendered"] = rendered is not None
        evidence["rendered_text_evidence"] = rendered
    except Exception as error:
        evidence["error"] = f"{type(error).__name__}: {error}"
    # Retain the article pane screenshot even when its rendered text is unavailable.
    try:
        guard.capture(proof, screenshot)
        evidence["screenshot"] = f"{screenshot}.png"
        if not evidence["body_rendered"]:
            names = proof / f"{screenshot}-accessibility.txt"
            guard.record_accessibility_tree(names)
            evidence["accessibility_diagnostic"] = names.name
    except Exception as error:
        evidence["capture_error"] = f"{type(error).__name__}: {error}"
    return evidence


def run_round(app, source, input_rows, sha, proof, round_number):
    proof.mkdir()
    env = {**os.environ, "QT_ACCESSIBILITY": "1", "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
           "QT_QPA_PLATFORM": "xcb", "QT_STYLE_OVERRIDE": "Fusion", "QT_QPA_PLATFORMTHEME": "",
           "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    env.pop("NO_AT_BRIDGE", None)
    wanted_urls = {row["url"] for row in input_rows}
    out = {"round": round_number, "input_sha256": sha, "status": "started"}
    step = "start"
    with TemporaryDirectory(prefix="brew-readwise-rssguard-") as folder:
        runtime = Path(folder)
        (runtime / "config").mkdir()
        database = runtime / "database" / "database.db"
        with (proof / "rssguard.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen([str(app), "--data", str(runtime)],
                                       env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                step = "empty local profile"
                guard.create_account()
                counts, _, _ = destination_state(database)
                if any(counts.values()):
                    raise RuntimeError("Profile was not empty before import")
                out["empty_baseline"] = counts
                if file_sha(source) != sha:
                    raise ValueError("Input changed before native import")
                step = "native OPML import"
                out["import"] = import_native(source, proof)
                step = "native OPML re-export"
                export = proof / "re-export.opml"
                guard.run_export(export, proof)
                dialog = guard.find("Export feeds", {"dialog", "frame"})
                guard.click(guard.find("Close", guard.BUTTONS, root=dialog))
                exported = inspect_opml(export)
                _, import_rows, _ = destination_state(database)
                out["export_sha256"] = file_sha(export)
                out["native_export"] = exported
                out["stored_at_import"] = import_rows
                if any(row["url"] not in wanted_urls for row in exported):
                    raise RuntimeError("Native export contains an unplanned source")
                step = "Fetch all"
                guard.click(guard.find("Fetch all", guard.BUTTONS))
                deadline = time.monotonic() + 65
                while True:
                    counts, rows, items = destination_state(database)
                    if (rows and all(items[row["url"]] for row in rows)) or time.monotonic() >= deadline:
                        break
                    time.sleep(0.7)
                out.update({"after_fetch": counts, "stored_feeds": rows,
                            "native_export_matches_db": comparable(import_rows) == comparable(exported),
                            "same_url_name_path": comparable(rows) == comparable(input_rows),
                            "refresh_changed_url_name_path": comparable(import_rows) != comparable(rows),
                            "missing_urls": sorted(wanted_urls - {row["url"] for row in rows})})
                if any(row["url"] not in wanted_urls for row in rows):
                    raise RuntimeError("Live profile contains an unplanned source")
                step = "first article views"
                out["article_views"] = []
                for index, row in enumerate(rows, 1):
                    received = items[row["url"]]
                    if not received:
                        observation = {"source": row["url"], "stored_item_count": 0, "body_rendered": False}
                    else:
                        try:
                            observation = read_first(row, received, proof, index)
                        except (TimeoutError, RuntimeError) as error:
                            observation = {"source": row["url"], "stored_item_count": len(received),
                                           "body_rendered": False, "error": str(error)}
                    out["article_views"].append(observation)
                out["status"] = "observed"
            except Exception as error:
                out["status"] = "error"
                out["failure_step"] = step
                out["error"] = f"{type(error).__name__}: {error}"
                try:
                    guard.capture(proof, "failure")
                    guard.record_accessibility_tree(proof / "accessibility.txt")
                except Exception:
                    pass
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=8)
                out["process_closed"] = process.poll() is not None
    out["profile_removed"] = not runtime.exists()
    if file_sha(source) != sha:
        raise ValueError("Input changed during native import")
    (proof / "round.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("app", "opml", "evidence"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--sha256", required=True)
    options = parser.parse_args()
    app, source, evidence = [value.resolve() for value in (options.app, options.opml, options.evidence)]
    if os.name != "posix" or not os.environ.get("DISPLAY") or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        raise SystemExit("Use a worker with its own Xvfb and D-Bus session")
    raw = source.read_bytes()
    if len(raw) > 96_000 or b"<!DOCTYPE" in raw.upper() or file_sha(source) != options.sha256.lower():
        raise ValueError("Unexpected native input hash or format")
    input_rows = inspect_opml(source)
    urls = {row["url"] for row in input_rows}
    if not 1 <= len(urls) <= 12 or len(urls) != len(input_rows) or any(not accepted_url(url) for url in urls):
        raise ValueError("Expected a small OPML with distinct tested public addresses")
    evidence.mkdir()
    wm = subprocess.Popen(["openbox"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        version_proc = subprocess.run([str(app), "--version"], capture_output=True, text=True, timeout=15)
        version = (version_proc.stdout + version_proc.stderr).strip()
        if version_proc.returncode or "5.3.0" not in version:
            raise RuntimeError("Unexpected RSS Guard release")
        rounds = [run_round(app, source, input_rows, options.sha256.lower(), evidence / f"round-{i}", i)
                  for i in (1, 2)]
    finally:
        wm.terminate()
        wm.wait(timeout=8)
    accepted = all(row["status"] == "observed" and row["profile_removed"] and row["process_closed"]
                   and row["native_export_matches_db"] and not row["missing_urls"]
                   and len(row["article_views"]) == len(urls)
                   and all(view["body_rendered"] for view in row["article_views"]) for row in rounds)
    summary = {"reader": version, "input_sha256": options.sha256.lower(), "input": input_rows,
               "rounds": rounds, "acceptance_passed": accepted}
    (evidence / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"accepted": accepted, "rounds": [row["status"] for row in rounds]}), flush=True)
    return 0 if accepted else 2


if __name__ == "__main__":
    raise SystemExit(main())
