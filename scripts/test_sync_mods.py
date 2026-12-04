"""Offline regression tests for the daily index sync."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import zipfile

from scripts import sync_mods


def zip_payload():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("mod.dll", b"offline fixture")
    return data.getvalue()


def release(repo, tag, *filenames):
    release_url = f"https://github.com/{repo}/releases"
    return {
        "tag_name": tag,
        "html_url": f"{release_url}/tag/{tag}",
        "draft": False,
        "prerelease": False,
        "body": "Upstream release notes",
        "assets": [
            {"name": name, "browser_download_url": f"{release_url}/download/{tag}/{name}",
             "size": len(zip_payload())}
            for name in filenames
        ],
    }


def github_mod(repo, filename, *, source_tag=None):
    source = f"https://github.com/{repo}"
    tag = source_tag or "v1.2.0"
    return {
        "id": "my_mod",
        "version": "1.2.0",
        "sourceUrl": f"{source}/releases/tag/{tag}" if source_tag else source,
        "filename": filename,
        "downloadMode": "direct",
        "downloadUrls": [f"{source}/releases/download/{tag}/{filename}"],
    }


def nexus_record(mod_id, version):
    return {
        "modId": mod_id,
        "version": version,
        "name": "Upstream name",
        "summary": "Updated summary",
        "description": "[b]Updated details[/b]",
        "updatedAt": "2026-11-30T01:00:00Z",
    }


def steam_record(file_id, *, title="Fixture mod", timestamp=1_800_000_000):
    return {
        "publishedfileid": file_id,
        "result": 1,
        "title": title,
        "description": "[b]Updated details[/b]",
        "time_updated": timestamp,
    }


class SyncModsTests(unittest.TestCase):
    def test_numeric_versions(self):
        self.assertTrue(sync_mods.is_newer_version("V1.10", "1.9.3"))
        self.assertFalse(sync_mods.is_newer_version("1.3", "1.3.0.0"))
        self.assertFalse(sync_mods.is_newer_version("1.2", "1.3"))
        for invalid in ("", "1..2", "release-1.3", "1.3-rc1", "latest", None, 42):
            with self.subTest(invalid=invalid):
                self.assertEqual(sync_mods.version_key(invalid), ())
                self.assertFalse(sync_mods.is_newer_version(invalid, "1.0"))
                self.assertFalse(sync_mods.is_newer_version("2.0", invalid))

    def test_description_cleanup_and_limit(self):
        self.assertEqual(sync_mods.clean_description(" [b][i]Hello[/i][/b] ", bbcode=True), "Hello")
        rich_text = "[url=https://example.com]Read[/url] [img]https://example.com/image.png[/img]\n[list][*]First[/list]"
        cleaned = sync_mods.clean_description(rich_text, bbcode=True)
        self.assertIn("Read", cleaned)
        self.assertIn("First", cleaned)
        self.assertNotIn("[", cleaned)
        self.assertNotIn("image.png", cleaned)
        self.assertEqual(sync_mods.clean_description("[b]" + "x" * 1600 + "[/b]", bbcode=True),
                         "x" * 1500)

    def test_github_simple_release_replaces_verified_download_fields(self):
        mod = github_mod("Maker/My-Mod", "my_mod-1.2.0.zip")
        self.assertEqual(sync_mods.github_source(mod), ("maker/my-mod", None))
        new_release = release("Maker/My-Mod", "v1.10.0", "my_mod-1.10.0.zip")
        payload = zip_payload()
        with patch.object(sync_mods, "request_bytes", return_value=payload) as download:
            original = mod.copy()
            fields = sync_mods.github_update(mod, [new_release])
        self.assertEqual(mod, original)
        self.assertEqual(fields["version"], "1.10.0")
        self.assertEqual(fields["filename"], "my_mod-1.10.0.zip")
        self.assertEqual(fields["downloadUrls"], [new_release["assets"][0]["browser_download_url"]])
        self.assertEqual(fields["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(download.call_count, 1)

    def test_shared_tagged_releases_keep_the_existing_tag_and_asset_identity(self):
        repo = "Maker/Collection"
        mod = github_mod(repo, "my_mod-1.2.0.zip", source_tag="my-mod-v1.2.0")
        self.assertEqual(sync_mods.github_source(mod), ("maker/collection", "my-mod-v1.2.0"))
        matching = release(repo, "my-mod-v1.3.0", "my_mod-1.3.0.zip")
        unrelated = release(repo, "other-mod-v9.0.0", "other_mod-9.0.0.zip")
        different_prefix = release(repo, "my-mod-9.0.0", "my_mod-9.0.0.zip")
        with patch.object(sync_mods, "request_bytes", return_value=zip_payload()):
            fields = sync_mods.github_update(
                mod, [unrelated, different_prefix, matching], source_tag="my-mod-v1.2.0", shared_repo=True
            )
        self.assertEqual(fields["version"], "1.3.0")
        self.assertEqual(fields["filename"], "my_mod-1.3.0.zip")

    def test_unscoped_monorepo_uses_asset_version_and_rejects_wrong_singleton(self):
        repo = "Maker/Collection"
        mod = github_mod(repo, "PS-my_mod-1.2.0.zip")
        date_tag = "v2026.12.03"
        wrong = release(repo, date_tag, "PS-other_mod-9.0.0.zip")
        addon = release(repo, date_tag, "PS-my_mod-addon-9.0.0.zip")
        matching = release(repo, date_tag, "PS-other_mod-9.0.0.zip", "PS-my_mod-1.3.0.zip")
        with patch.object(sync_mods, "request_bytes", return_value=zip_payload()) as download:
            self.assertEqual(sync_mods.github_update(mod, [wrong], shared_repo=True), {})
            self.assertEqual(sync_mods.github_update(mod, [addon], shared_repo=True), {})
            download.assert_not_called()
            fields = sync_mods.github_update(mod, [matching], shared_repo=True)
        self.assertEqual(fields["version"], "1.3.0")
        self.assertEqual(fields["filename"], "PS-my_mod-1.3.0.zip")

    def test_github_conflicting_equal_version_assets_do_not_get_downloaded(self):
        repo = "Maker/Collection"
        mod = github_mod(repo, "my_mod-1.2.0.zip")
        candidates = release(repo, "v2026.12.03", "my_mod-1.3.0.zip", "my-mod-1.3.0.zip")
        with patch.object(sync_mods, "request_bytes") as download:
            self.assertEqual(sync_mods.github_update(mod, [candidates], shared_repo=True), {})
            download.assert_not_called()

    def test_invalid_github_zip_does_not_change_the_index(self):
        repo = "Maker/My-Mod"
        mod = github_mod(repo, "my_mod-1.2.0.zip")
        original = mod.copy()
        candidate = release(repo, "v1.3.0", "my_mod-1.3.0.zip")
        warning_output = io.StringIO()
        with (
            contextlib.redirect_stderr(warning_output),
            patch.object(sync_mods, "request_json", return_value=[candidate]),
            patch.object(sync_mods, "request_bytes", return_value=b"not a ZIP"),
        ):
            self.assertEqual(sync_mods.sync_index({"mods": [mod]}), [])
        self.assertEqual(mod, original)
        self.assertIn(mod["id"], warning_output.getvalue())

    def test_nexus_batch_response_and_monotonic_patch(self):
        mod_id = 69
        mod = {
            "version": "1.9",
            "sourceUrl": "https://www.nexusmods.com/probablystolen/mods/69",
            "downloadMode": "webpage",
        }
        response = {"data": {"legacyModsByDomain": {"nodes": [nexus_record(mod_id, "1.10"), nexus_record(624, "1.0")]}}}
        with patch.object(sync_mods, "request_json", return_value=response) as request:
            records = sync_mods.fetch_nexus_mods([mod_id, 624])
        request.assert_called_once()
        payload = request.call_args.kwargs["data"]
        self.assertIsInstance(json.loads(payload), dict)
        self.assertIn("69", payload.decode())
        self.assertIn("624", payload.decode())
        self.assertEqual(set(records), {69, 624})
        self.assertEqual(sync_mods.nexus_id(mod), mod_id)
        fields = sync_mods.nexus_update(mod, records[mod_id], mod_id)
        self.assertEqual(fields["version"], "1.10")
        self.assertEqual(fields["description"], "Updated details")
        self.assertEqual(fields["downloadPageUrl"], "https://www.nexusmods.com/probablystolen/mods/69?tab=files")
        self.assertEqual(mod["version"], "1.9")
        self.assertEqual(sync_mods.nexus_update(mod, nexus_record(mod_id, "1.8"), mod_id), {})

    def test_steam_batch_response_and_timestamp_policy(self):
        file_id = "3838285218"
        mod = {
            "version": "1.9",
            "sourceUrl": f"https://steamcommunity.com/sharedfiles/filedetails/?id={file_id}",
            "downloadMode": "webpage",
        }
        current = steam_record(file_id)
        response = {"response": {"publishedfiledetails": [current, {"publishedfileid": "9", "result": 9}]}}
        with patch.object(sync_mods, "request_json", return_value=response) as request:
            records = sync_mods.fetch_steam_mods([file_id, "9"])
        self.assertEqual(set(records), {file_id})
        self.assertEqual(sync_mods.steam_id(mod), file_id)
        parameters = parse_qs(request.call_args.kwargs["data"].decode())
        self.assertEqual(parameters["itemcount"], ["2"])
        self.assertEqual(parameters["publishedfileids[0]"], [file_id])
        self.assertEqual(sync_mods.steam_update(mod, records[file_id], file_id), {})
        self.assertEqual(sync_mods.steam_update(mod, records[file_id], file_id, init_timestamps=True),
                         {"steamUpdatedAt": current["time_updated"]})
        self.assertNotIn("steamUpdatedAt", mod)

        newer = steam_record(file_id, title="Fixture mod v1.10")
        fields = sync_mods.steam_update(mod, newer, file_id)
        self.assertEqual(fields["version"], "1.10")
        self.assertEqual(fields["description"], "Updated details")
        self.assertEqual(fields["downloadPageUrl"], mod["sourceUrl"])
        older_version = steam_record(file_id, title="Fixture mod v1.8")
        tracked = {**mod, "steamUpdatedAt": current["time_updated"] - 1}
        fields = sync_mods.steam_update(tracked, older_version, file_id)
        self.assertEqual(fields["steamUpdatedAt"], current["time_updated"])
        self.assertEqual(fields["description"], "Updated details")
        self.assertNotIn("version", fields)
        self.assertEqual(sync_mods.steam_update({**tracked, **fields}, older_version, file_id), {})

    def test_main_dry_run_checks_all_sources_and_caches_shared_repo(self):
        index_path = Path(__file__).resolve().parents[1] / "workshop-index.json"
        original = index_path.read_bytes()
        github_repos = []
        upstream = {
            "kcn-judu/probablystolen-demandhighlight": [
                release("kcn-judu/probablystolen-demandhighlight", "v1.3.0", "demand_highlight-1.3.0.zip")
            ],
            "fasuzo/probablystolenmod": [
                release("fasuzo/probablystolenmod", "v2026.12.03", "PS-auto_uv_lamp-2.1.0.zip")
            ],
        }

        def request_json(url, **kwargs):
            parsed = urlsplit(url)
            if parsed.hostname == "api.github.com":
                repo = parsed.path.removeprefix("/repos/").split("/releases")[0].casefold()
                github_repos.append(repo)
                if repo == "kcn-judu/probablystolen-quickcall":
                    raise OSError("fixture outage")
                return upstream.get(repo, [])
            if parsed.hostname.endswith("nexusmods.com"):
                return {"data": {"legacyModsByDomain": {"nodes": [nexus_record(69, "1.2.0")]}}}
            if parsed.hostname == "api.steampowered.com":
                return {"response": {"publishedfiledetails": [
                    steam_record("3838285218", title="Better Recorder v1.3.0")
                ]}}
            self.fail(f"Unexpected request: {url}")

        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
            patch.object(sync_mods, "request_json", side_effect=request_json),
            patch.object(sync_mods, "request_bytes", return_value=zip_payload()),
            patch.object(sync_mods, "write_index") as write,
        ):
            self.assertEqual(sync_mods.main(["--index", str(index_path), "--dry-run"]), 0)
        write.assert_not_called()
        self.assertEqual(index_path.read_bytes(), original)
        self.assertEqual(github_repos.count("fasuzo/probablystolenmod"), 1)
        self.assertIn("fixture outage", stderr.getvalue())
        for mod_id in ("demand_highlight", "auto_uv_lamp", "kale98.appraisal_assistant", "sfi.betterrecorder"):
            self.assertIn(f"Updated {mod_id} ", stdout.getvalue())
        self.assertIn("Dry run: would update 4 of ", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
