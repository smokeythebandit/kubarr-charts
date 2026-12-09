"""jellyfin_plugin_updates finds newer pinned plugin releases and rewrites values.

Dependabot reads image tags only, so the release zips pinned in the Jellyfin
chart (Jellyfin Enhanced and jellyfinPlugins) never move on their own.
"""

import hashlib
import importlib.util
import io
import json
import sys
import textwrap
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load():
    spec = importlib.util.spec_from_file_location(
        "jellyfin_plugin_updates", HERE / "ci" / "jellyfin_plugin_updates.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("jellyfin_plugin_updates", module)
    spec.loader.exec_module(module)
    return module


updates = load()

VALUES = textwrap.dedent("""\
    jellyfinEnhanced:
      enabled: true
      version: "12.15.0.0"
      # Jellyfin ABI the release zip targets.
      targetAbi: "12.0.0.0"
      sha256: 19c8b691557be4b342562069e610756e294bd4648eefe1f25504c3014d90e2fb
      # Override for a mirror; defaults to the GitHub release asset.
      url: ""

    jellyfinPlugins:
      enabled: true
      plugins:
        # Keep this comment.
        - name: File Transformation
          enabled: true
          guid: 5e87cc92-571a-4d8d-8d98-d2d4147f9f90
          version: "3.0.3.0"
          targetAbi: "12.0.0.0"
          assembly: Jellyfin.Plugin.FileTransformation.dll
          url: https://example.invalid/ft/3.0.3.0/Release-12.0.0.zip
          sha256: e4a4c777aba618185b2f1107010c5e19bb4504de1257dbc791c700a05a3e96c8
          description: Lets other plugins transform the web client's files in memory.
        - name: Intro Skipper
          enabled: true
          guid: c83d86bb-a1e0-4c35-a113-e2101cf4ee6b
          version: "12.0.6.0"
          targetAbi: "12.2.0.0"
          assembly: IntroSkipper.dll
          url: https://example.invalid/is/v12.0.6.0.zip
          sha256: 28cb2b92ed51f0e6029c46295cd201be02fd50cba98d18f14defe6d52aa36352
          description: Detects intro and credit segments.
    """)


def zip_bytes(assembly, meta=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(assembly, "dll")
        if meta is not None:
            z.writestr("meta.json", json.dumps(meta))
    return buf.getvalue()


def manifest(guid, *versions):
    return [{"guid": guid, "name": "x", "versions": [
        {"version": v, "targetAbi": abi, "sourceUrl": url} for v, abi, url in versions]}]


class SelectionTests(unittest.TestCase):
    def test_abi_is_padded_to_four_parts(self):
        self.assertEqual(updates.parse_version("12.0"), (12, 0, 0, 0))
        self.assertEqual(updates.server_abi("12.4"), (12, 4, 0, 0))

    def test_newest_build_the_server_can_load_wins(self):
        candidates = [
            updates.Candidate("3.1.0.0", "12.0.0.0", "u1"),
            updates.Candidate("3.2.0.0", "12.0.0.0", "u2"),
            updates.Candidate("3.2.0.0", "10.11.0.0", "u3"),
            updates.Candidate("3.3.0.0", "13.0.0.0", "u4"),  # too new for 12.4
        ]
        best = updates.pick(candidates, updates.server_abi("12.4"))
        self.assertEqual(best.url, "u2")

    def test_nothing_loadable_gives_none(self):
        best = updates.pick([updates.Candidate("1.0.0.0", "13.0.0.0", "u")],
                            updates.server_abi("12.4"))
        self.assertIsNone(best)

    def test_manifest_versions_become_candidates(self):
        m = manifest("5e87cc92-571a-4d8d-8d98-d2d4147f9f90",
                     ("3.0.4.0", "12.1.0.0", "https://x/3.0.4.0.zip"))
        m += manifest("ffffffff-571a-4d8d-8d98-d2d4147f9f90",
                      ("9.0.0.0", "12.0.0.0", "https://x/other.zip"))
        found = updates.manifest_candidates(m, "5e87cc92-571a-4d8d-8d98-d2d4147f9f90")
        self.assertEqual(found, [updates.Candidate("3.0.4.0", "12.1.0.0", "https://x/3.0.4.0.zip")])

    def test_a_build_needing_a_newer_jellyfin_is_not_offered(self):
        m = manifest("c83d86bb-a1e0-4c35-a113-e2101cf4ee6b",
                     ("12.0.8.0", "12.4.0.0", "https://x/8.zip"),
                     ("12.0.6.0", "12.2.0.0", "https://x/6.zip"))
        found = updates.manifest_candidates(m, "c83d86bb-a1e0-4c35-a113-e2101cf4ee6b")
        self.assertEqual(updates.pick(found, updates.server_abi("12.3")).version, "12.0.6.0")
        self.assertEqual(updates.pick(found, updates.server_abi("12.4")).version, "12.0.8.0")


class RewriteTests(unittest.TestCase):
    def test_plugin_entry_is_rewritten_in_place(self):
        out = updates.rewrite_plugin(VALUES, "5e87cc92-571a-4d8d-8d98-d2d4147f9f90",
                                     version="3.0.4.0", target_abi="12.1.0.0",
                                     url="https://example.invalid/ft/3.0.4.0/Release-12.1.0.zip",
                                     sha256="a" * 64)
        self.assertIn('version: "3.0.4.0"', out)
        self.assertIn('targetAbi: "12.1.0.0"', out)
        self.assertIn("sha256: " + "a" * 64, out)
        self.assertIn("# Keep this comment.", out)
        # The other plugin is untouched.
        self.assertIn('version: "12.0.6.0"', out)
        self.assertEqual(len(out.splitlines()), len(VALUES.splitlines()))

    def test_enhanced_keeps_its_default_url_when_it_matches(self):
        default = updates.enhanced_default_url("12.19.0.0", "12.0.0.0")
        out = updates.rewrite_enhanced(VALUES, version="12.19.0.0", target_abi="12.0.0.0",
                                       url=default, sha256="b" * 64)
        self.assertIn('version: "12.19.0.0"', out)
        self.assertIn('url: ""', out)
        self.assertIn("sha256: " + "b" * 64, out)

    def test_enhanced_pins_a_url_that_differs_from_the_default(self):
        out = updates.rewrite_enhanced(VALUES, version="12.19.0.0", target_abi="12.0.0.0",
                                       url="https://mirror.invalid/je.zip", sha256="b" * 64)
        self.assertIn('url: "https://mirror.invalid/je.zip"', out)


class ApplyTests(unittest.TestCase):
    def test_download_is_checked_and_shipped_meta_sets_the_abi(self):
        data = zip_bytes("IntroSkipper.dll", {"targetAbi": "12.2.0.0"})
        update = updates.Update(
            key="c83d86bb-a1e0-4c35-a113-e2101cf4ee6b", name="Intro Skipper",
            assembly="IntroSkipper.dll", current="12.0.6.0",
            candidate=updates.Candidate("12.0.8.0", "12.0.0.0", "https://x/8.zip"))
        out = updates.apply(VALUES, update, fetch=lambda url: data)
        self.assertIn('version: "12.0.8.0"', out)
        self.assertIn('targetAbi: "12.2.0.0"', out)
        self.assertIn("sha256: " + hashlib.sha256(data).hexdigest(), out)

    def test_zip_without_the_assembly_is_refused(self):
        update = updates.Update(
            key="5e87cc92-571a-4d8d-8d98-d2d4147f9f90", name="File Transformation",
            assembly="Jellyfin.Plugin.FileTransformation.dll", current="3.0.3.0",
            candidate=updates.Candidate("3.0.4.0", "12.1.0.0", "https://x/ft.zip"))
        with self.assertRaises(updates.UpdateError):
            updates.apply(VALUES, update, fetch=lambda url: zip_bytes("Other.dll"))


class CoverageTests(unittest.TestCase):
    def test_every_pinned_plugin_in_the_chart_has_a_source(self):
        import yaml
        values = yaml.safe_load((HERE.parent / "media-server/jellyfin/values.yaml").read_text())
        for plugin in values["jellyfinPlugins"]["plugins"]:
            self.assertIn(plugin["guid"], updates.SOURCES, plugin["name"])
        self.assertIn(updates.ENHANCED, updates.SOURCES)


if __name__ == "__main__":
    unittest.main()
