#!/usr/bin/env python3
"""Find newer releases of the plugin zips the Jellyfin chart pins.

Dependabot only reads image tags, so Jellyfin Enhanced and the jellyfinPlugins
entries (each a release zip plus its sha256 in values.yaml) never move on their
own. This reads each plugin's Jellyfin repository manifest, picks the newest
build whose targetAbi the chart's Jellyfin can load, and reports it. Release
tags are not a substitute: Intro Skipper tags 12.0.8.0 as "12.0" while its
manifest says it needs Jellyfin 12.4. With --apply it downloads the
zip, checks it holds the plugin's assembly, and rewrites the entry's version,
targetAbi, url and sha256 in values.yaml (textually, keeping comments).

    python3 tests/ci/jellyfin_plugin_updates.py            # report only
    python3 tests/ci/jellyfin_plugin_updates.py --apply    # rewrite values.yaml
"""

import argparse
import hashlib
import io
import json
import re
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "media-server" / "jellyfin"

# Jellyfin Enhanced lives under its own values key, not in jellyfinPlugins.
ENHANCED = "jellyfinEnhanced"
ENHANCED_GUID = "f69e946a-4b3c-4e9a-8f0a-8d7c1b2c4d9b"
PARADOX = "https://www.iamparadox.dev/jellyfin/plugins/manifest.json"

# The Jellyfin plugin repository manifest each pinned plugin publishes, keyed
# by guid (ENHANCED for Jellyfin Enhanced).
SOURCES = {
    ENHANCED: {"manifest": "https://raw.githubusercontent.com/n00bcodr/Jellyfin-Enhanced/main/manifest.json",
               "guid": ENHANCED_GUID},
    "5e87cc92-571a-4d8d-8d98-d2d4147f9f90": {"manifest": PARADOX},  # File Transformation
    "5b6550fa-a014-4f4c-8a2c-59a43680ac6d": {"manifest": PARADOX},  # Plugin Pages
    "fbacd0b6-fd46-4a05-b0a4-2045d6a135b0": {"manifest": PARADOX},  # Custom Tabs
    "c83d86bb-a1e0-4c35-a113-e2101cf4ee6b": {                       # Intro Skipper
        "manifest": "https://raw.githubusercontent.com/intro-skipper/manifest/main/12.0/manifest.json"},
    "73833d5f-0bcb-45dc-ab8b-7ce668f4345d": {                       # InPlayerEpisodePreview
        "manifest": "https://raw.githubusercontent.com/Namo2/InPlayerEpisodePreview/master/manifest.json"},
    "8c5d0e91-4f2a-4b6d-9e3f-1a7c8d9e0f2b": {                       # Moonbase
        "manifest": "https://raw.githubusercontent.com/Moonfin-Client/Plugin/master/manifest.json"},
}


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    version: str
    target_abi: str
    url: str


@dataclass(frozen=True)
class Update:
    key: str  # guid, or ENHANCED
    name: str
    assembly: str
    current: str
    candidate: Candidate


def parse_version(text):
    """`12.0` -> (12, 0, 0, 0): Jellyfin versions and ABIs have four parts."""
    parts = [int(p) for p in str(text).split(".")]
    return tuple((parts + [0, 0, 0, 0])[:4])


def server_abi(app_version):
    return parse_version(app_version)


def pick(candidates, abi):
    """Newest version the server can load; for one version, the newest ABI."""
    loadable = [c for c in candidates if parse_version(c.target_abi) <= abi]
    if not loadable:
        return None
    return max(loadable, key=lambda c: (parse_version(c.version), parse_version(c.target_abi)))


def manifest_candidates(manifest, guid):
    found = []
    for plugin in manifest:
        if str(plugin.get("guid", "")).lower() != guid.lower():
            continue
        for v in plugin.get("versions", []):
            if v.get("version") and v.get("targetAbi") and str(v.get("sourceUrl", "")).startswith("https://"):
                found.append(Candidate(str(v["version"]), str(v["targetAbi"]), v["sourceUrl"]))
    return found


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "kubarr-charts-plugin-updates"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def candidates_for(key, fetch=fetch):
    source = SOURCES[key]
    return manifest_candidates(json.loads(fetch(source["manifest"])), source.get("guid", key))


def pinned(values):
    """(key, name, assembly, version) for each pinned plugin that is enabled."""
    out = []
    je = values.get(ENHANCED) or {}
    if je.get("enabled"):
        out.append((ENHANCED, "Jellyfin Enhanced", "Jellyfin.Plugin.JellyfinEnhanced.dll", str(je["version"])))
    plugins = values.get("jellyfinPlugins") or {}
    if plugins.get("enabled"):
        for p in plugins.get("plugins", []):
            if p.get("enabled"):
                out.append((p["guid"], p["name"], p["assembly"], str(p["version"])))
    return out


def find_updates(values, app_version, fetch=fetch):
    abi = server_abi(app_version)
    found, problems = [], []
    for key, name, assembly, current in pinned(values):
        if key not in SOURCES:
            problems.append(f"{name}: no release source known")
            continue
        try:
            best = pick(candidates_for(key, fetch), abi)
        except Exception as exc:  # one broken source must not hide the others
            problems.append(f"{name}: {exc}")
            continue
        if best and parse_version(best.version) > parse_version(current):
            found.append(Update(key, name, assembly, current, best))
    return found, problems


# --- values.yaml rewriting ---------------------------------------------------

def _set_field(lines, start, end, field, value):
    pattern = re.compile(rf"^(\s*){re.escape(field)}:\s.*$")
    for i in range(start, end):
        match = pattern.match(lines[i])
        if match:
            lines[i] = f"{match.group(1)}{field}: {value}"
            return
    raise UpdateError(f"no {field}: line to rewrite")


def _enhanced_block(lines):
    start = next((i for i, l in enumerate(lines) if l.rstrip() == f"{ENHANCED}:"), None)
    if start is None:
        raise UpdateError(f"no {ENHANCED}: block in values.yaml")
    end = next((i for i in range(start + 1, len(lines)) if lines[i] and not lines[i][0].isspace()
                and not lines[i].startswith("#")), len(lines))
    return start, end


def _plugin_block(lines, guid):
    at = next((i for i, l in enumerate(lines) if re.match(rf"^\s*guid:\s*{re.escape(guid)}\s*$", l)), None)
    if at is None:
        raise UpdateError(f"no plugin with guid {guid} in values.yaml")
    start = next(i for i in range(at, -1, -1) if re.match(r"^\s*- name:", lines[i]))
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and (len(line) - len(line.lstrip()) <= indent):
            break
        end += 1
    return start, end


def _rewrite(text, block, fields):
    lines = text.split("\n")
    start, end = block(lines)
    for field, value in fields:
        _set_field(lines, start, end, field, value)
    return "\n".join(lines)


def rewrite_plugin(text, guid, *, version, target_abi, url, sha256):
    return _rewrite(text, lambda lines: _plugin_block(lines, guid), [
        ("version", f'"{version}"'), ("targetAbi", f'"{target_abi}"'), ("url", url), ("sha256", sha256)])


def enhanced_default_url(version, target_abi):
    """The URL the chart builds when jellyfinEnhanced.url is empty."""
    abi = re.sub(r"\.0$", "", target_abi)
    return (f"https://github.com/n00bcodr/Jellyfin-Enhanced/releases/download/{version}/"
            f"Jellyfin.Plugin.JellyfinEnhanced_{abi}.zip")


def rewrite_enhanced(text, *, version, target_abi, url, sha256):
    pinned_url = '""' if url == enhanced_default_url(version, target_abi) else f'"{url}"'
    return _rewrite(text, _enhanced_block, [
        ("version", f'"{version}"'), ("targetAbi", f'"{target_abi}"'), ("sha256", sha256), ("url", pinned_url)])


def apply(text, update, fetch=fetch):
    """Download the candidate, check it, and return values.yaml rewritten."""
    c = update.candidate
    data = fetch(c.url)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = set(z.namelist())
            meta = json.loads(z.read("meta.json")) if "meta.json" in names else {}
    except (zipfile.BadZipFile, ValueError) as exc:
        raise UpdateError(f"{update.name} {c.version}: unreadable zip ({exc})") from exc
    if update.assembly not in names:
        raise UpdateError(f"{update.name} {c.version}: zip has no {update.assembly}")
    # A shipped meta.json is what Jellyfin reads, so its ABI is the true one.
    target_abi = str(meta.get("targetAbi") or c.target_abi)
    sha256 = hashlib.sha256(data).hexdigest()
    if update.key == ENHANCED:
        return rewrite_enhanced(text, version=c.version, target_abi=target_abi, url=c.url, sha256=sha256)
    return rewrite_plugin(text, update.key, version=c.version, target_abi=target_abi, url=c.url, sha256=sha256)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="rewrite values.yaml with the updates found")
    args = parser.parse_args(argv)

    values_path = CHART / "values.yaml"
    text = values_path.read_text()
    app_version = str(yaml.safe_load((CHART / "Chart.yaml").read_text())["appVersion"])
    found, problems = find_updates(yaml.safe_load(text), app_version)

    for p in problems:
        print(f"::warning::{p}")
    if not found:
        print(f"All pinned Jellyfin plugins are current for Jellyfin {app_version}.")
        return 0
    for u in found:
        print(f"{u.name}: {u.current} -> {u.candidate.version} (targetAbi {u.candidate.target_abi})")
    if args.apply:
        for u in found:
            try:
                text = apply(text, u)
            except UpdateError as exc:
                print(f"::warning::{exc}")
        values_path.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
