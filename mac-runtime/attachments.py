"""Restore stable evidence names when the XCTest sandbox disallows direct writes."""

from pathlib import Path
import json
import re
import shutil
import sys


source, proof = map(Path, sys.argv[1:3])
manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
label = re.compile(r"^brew-([a-z0-9_-]+)_\d+_[0-9A-Fa-f-]+\.[a-z]+$")
structured = {"reading-observations": ".json", "before-cutoff-requests": ".jsonl"}

for test in manifest:
    for attachment in test.get("attachments", []):
        name = label.match(attachment.get("suggestedHumanReadableName") or "")
        if name is None:
            continue
        name = name[1]
        attachment_file = source / Path(attachment["exportedFileName"]).name
        extension = structured.get(name, ".png" if attachment_file.suffix == ".png" else ".txt")
        destination = proof / (name + extension)
        if not destination.exists():
            shutil.copyfile(attachment_file, destination)
