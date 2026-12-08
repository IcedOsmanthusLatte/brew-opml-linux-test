"""Describe one fresh hosted Mac run and write its test config."""

import json
import pathlib
import sys
import xml.etree.ElementTree as ET


(
    _, scratch_dir, proof_dir, app, mode, repeat, bundle_path, bundle_id,
    version, build, release_url, release_sha256,
) = sys.argv
scratch = pathlib.Path(scratch_dir)
proof = pathlib.Path(proof_dir)
origin = "http://127.0.0.1:18765"
samples = [
    {
        "id": "full",
        "feed_title": "Brew Fixture Full Feed",
        "article_title": "Brew Fixture Full Article",
        "body": "BREW FULL BODY JUNIPER 4729",
        "excerpt": None,
        "marker": [0, 180, 134],
    },
    {
        "id": "excerpt",
        "feed_title": "Brew Fixture Excerpt Feed",
        "article_title": "Brew Fixture Excerpt Article",
        "body": "BREW EXCERPT FULL BODY AMBER 6184",
        "excerpt": "BREW EXCERPT ONLY WILLOW 3051",
        "marker": [226, 74, 134],
    },
]

opml = ET.Element("opml", {"version": "2.0"})
head = ET.SubElement(opml, "head")
ET.SubElement(head, "title").text = "Brew Offline Experiment"
body = ET.SubElement(opml, "body")
for sample in samples:
    sample_id = sample["id"]
    title = sample["feed_title"]
    ET.SubElement(body, "outline", {
        "text": title,
        "title": title,
        "type": "rss",
        "xmlUrl": f"{origin}/{sample_id}.xml",
        "htmlUrl": f"{origin}/article/{sample_id}",
    })
fixture_path = scratch / "brew-offline.opml"
ET.ElementTree(opml).write(fixture_path, encoding="utf-8", xml_declaration=True)
(proof / "import-sample.opml").write_bytes(fixture_path.read_bytes())

config = {
    "app": app,
    "mode": mode,
    "repeat": int(repeat),
    "bundle_path": bundle_path,
    "bundle_id": bundle_id,
    "fixture_path": str(fixture_path),
    "proof_dir": str(proof),
    "version": version,
    "build": build,
    "release_url": release_url,
    "release_sha256": release_sha256,
    "origin": origin,
    "samples": samples,
}
config_bytes = json.dumps(config, indent=2).encode("utf-8") + b"\n"
(scratch / "config.json").write_bytes(config_bytes)
(proof / "run-config.json").write_bytes(config_bytes)
