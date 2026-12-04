"""Poll upstream mod metadata and update the launcher index atomically."""

import argparse
import hashlib
import io
import json
import os
import re
import sys
import urllib.request
import zipfile


USER_AGENT = "prosto-ios-modmarket-sync"
MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_DESCRIPTION = 1500
VERSION = r"[0-9]+(?:\.[0-9]+)*"
SOURCE_ERRORS = (OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile)


def version_key(value):
    """Return dotted components with insignificant trailing zeroes removed."""
    match = re.fullmatch(rf"[vV]?({VERSION})", value.strip()) if isinstance(value, str) else None
    if not match:
        return ()
    try:
        parts = [int(part) for part in match[1].split(".")]
    except ValueError:
        return ()
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer_version(candidate, current):
    candidate_key, current_key = version_key(candidate), version_key(current)
    return bool(candidate_key and current_key and candidate_key > current_key)


def warning(scope, message):
    print(f"Warning [{scope}] {message}", file=sys.stderr)


def request_bytes(url, *, data=None, headers=None, limit=MAX_JSON_BYTES):
    request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            length = response.headers.get("Content-Length")
            if length is not None and int(length) > limit:
                raise ValueError(f"Response exceeds {limit} bytes")
            body = response.read(limit + 1)
    except urllib.request.http.client.HTTPException as exc:
        raise OSError(f"Incomplete or invalid HTTP response: {exc}") from exc
    if len(body) > limit:
        raise ValueError(f"Response exceeds {limit} bytes")
    if length is not None and len(body) != int(length):
        raise ValueError("Response length did not match Content-Length")
    return body


def request_json(url, *, data=None, headers=None):
    return json.loads(request_bytes(url, data=data, headers={"Accept": "application/json", **(headers or {})}))


def clean_description(value, *, bbcode=False):
    """Trim and cap description text, optionally removing supported BBCode."""
    if not isinstance(value, str):
        return ""
    if bbcode:
        value = re.sub(r"\[img(?:=[^\]]*)?\].*?\[/img\]", "", value, flags=re.I | re.S)
        value = re.sub(r"\[(?:\*|li)\]", "\n• ", value, flags=re.I)
        value = re.sub(r"\[(?:br|/h[1-6]|/?(?:list|olist|ul|ol|p))(?:=[^\]]*)?\]", "\n", value, flags=re.I)
        value = re.sub(
            r"\[/?(?:b|i|u|s|strike|h[1-6]|url|color|size|font|spoiler|quote|code|center|left|right|noparse|li)(?:=[^\]]*)?\]",
            "", value, flags=re.I,
        )
    value = re.sub(r"\n{3,}", "\n\n", value.replace("\r\n", "\n").replace("\r", "\n"))
    return value.strip()[:MAX_DESCRIPTION].rstrip()


def source_url(value, *hosts):
    if not isinstance(value, str):
        return None
    parsed = urllib.parse.urlsplit(value)
    return parsed if parsed.scheme == "https" and parsed.netloc.lower() in hosts else None


def github_repo_url(value):
    parsed = source_url(value, "github.com", "www.github.com")
    if not parsed:
        return None
    match = re.fullmatch(r"/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)(?:/(.*))?", parsed.path)
    if not match or match[2] in {".", ".."}:
        return None
    repo = f"{match[1]}/{match[2].removesuffix('.git')}".lower()
    return repo, match[3] or ""


def github_source(mod):
    """Return (case-folded owner/repo, source tag or None), or None."""
    value = mod.get("sourceUrl")
    source = github_repo_url(value)
    if source:
        repo, path = source
        tag = urllib.parse.unquote(path.removeprefix("releases/tag/")) if path.startswith("releases/tag/") else None
        return repo, tag or None
    if source_url(value, "github.com", "www.github.com") or not value:
        urls = mod.get("downloadUrls")
        if isinstance(urls, list) and urls:
            download = github_repo_url(urls[0])
            if download:
                return download[0], None
    return None


def nexus_id(mod):
    """Return the integer Nexus mod ID or None."""
    parsed = source_url(mod.get("sourceUrl"), "nexusmods.com", "www.nexusmods.com")
    match = re.fullmatch(r"/probablystolen/mods/([0-9]+)/?", parsed.path) if parsed else None
    return int(match[1]) if match and int(match[1]) > 0 else None


def steam_id(mod):
    """Return the Steam published file ID as a string or None."""
    parsed = source_url(mod.get("sourceUrl"), "steamcommunity.com", "www.steamcommunity.com")
    if not parsed or parsed.path.rstrip("/") not in {"/sharedfiles/filedetails", "/workshop/filedetails"}:
        return None
    values = urllib.parse.parse_qs(parsed.query).get("id", [])
    return values[0] if len(values) == 1 and re.fullmatch(r"[1-9][0-9]*", values[0]) else None


def fetch_github_releases(repo):
    """Return a list of GitHub releases for the repository."""
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    releases = request_json(f"https://api.github.com/repos/{repo}/releases?per_page=25", headers=headers)
    if not isinstance(releases, list):
        raise ValueError("GitHub did not return a release list")
    return [release for release in releases if isinstance(release, dict) and not (release.get("draft") or release.get("prerelease"))]


def version_suffix(value):
    """Return the literal prefix and numeric version of a tag or filename stem."""
    if not isinstance(value, str):
        return "", ""
    match = re.fullmatch(rf"[vV]?({VERSION})", value.strip())
    if match:
        return "", match[1]
    match = re.fullmatch(rf"(.*?[-_. /])[vV]?({VERSION})", value.strip())
    return (match.string[:match.start(2)], match[2]) if match else (value, "")


def asset_identity(name):
    return "".join(re.findall(r"[^\W_]+", name.casefold()))


def zip_asset(mod, release, *, require_identity):
    assets = release.get("assets")
    if not isinstance(assets, list):
        return None
    zips = [
        asset for asset in assets if isinstance(asset, dict)
        and isinstance(asset.get("name"), str)
        and re.fullmatch(r"[^/\\]+\.zip", asset["name"], flags=re.I)
    ]
    if len(zips) == 1 and not require_identity:
        return zips[0]
    old_filename = mod.get("filename")
    old_identity = asset_identity(version_suffix(old_filename[:-4])[0]) if isinstance(old_filename, str) else ""
    mod_identity = asset_identity(mod["id"])
    # Localized catalog names can have an English translation after their Chinese title.
    names = mod.get("name", "")
    name_identities = [
        asset_identity(part) for part in re.findall(r"[A-Za-z0-9][A-Za-z0-9 _.-]*", names)
    ] if isinstance(names, str) else []
    identities = {identity for identity in [mod_identity, *name_identities] if len(identity) >= 3}
    ranked = []
    for asset in zips:
        stem = version_suffix(asset["name"][:-4])[0]
        identity = asset_identity(stem)
        if old_identity and identity == old_identity:
            ranked.append((2, asset))
        else:
            unprefixed = re.sub(r"^(?:ps|probably[-_ ]*stolen)[-_. ]+", "", stem, flags=re.I)
            if identity in identities or asset_identity(unprefixed) in identities:
                ranked.append((1, asset))
    if not ranked:
        return None
    best = max(score for score, _ in ranked)
    winners = [asset for score, asset in ranked if score == best]
    return winners[0] if len(winners) == 1 else None


def github_update(mod, releases, *, source_tag=None, shared_repo=False):
    """Return verified replacement fields or an empty dict. Never mutate mod."""
    source_prefix, source_version = version_suffix(source_tag)
    scoped = bool(source_prefix and source_version)
    candidates = []
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
            continue
        prefix, tag_version = version_suffix(release.get("tag_name"))
        if scoped and (prefix != source_prefix or not tag_version):
            continue
        asset = zip_asset(mod, release, require_identity=shared_repo and not scoped)
        if not asset:
            continue
        _, asset_version = version_suffix(asset["name"][:-4])
        tag_is_date = bool(re.fullmatch(r"(?:19|20)[0-9]{2}\.[0-9]{1,2}\.[0-9]{1,2}", tag_version))
        if (shared_repo and not scoped) or tag_is_date:
            candidate = asset_version
        else:
            candidate = tag_version or asset_version
        if is_newer_version(candidate, mod.get("version")):
            candidates.append((version_key(candidate), candidate, release, asset))
    if not candidates:
        return {}
    _, version, release, asset = max(candidates, key=lambda candidate: candidate[0])
    url = asset.get("browser_download_url")
    download = github_repo_url(url)
    source = github_source(mod)
    path_parts = download[1].split("/") if download else []
    if (
        not download or not source or download[0] != source[0]
        or path_parts[:2] != ["releases", "download"] or len(path_parts) < 4
        or urllib.parse.unquote(path_parts[-1]) != asset["name"]
    ):
        raise ValueError("Invalid GitHub release asset URL")
    size = asset.get("size")
    if isinstance(size, int) and size > MAX_ZIP_BYTES:
        raise ValueError(f"ZIP exceeds {MAX_ZIP_BYTES} bytes")
    body = request_bytes(url, limit=MAX_ZIP_BYTES)
    if len(body) > MAX_ZIP_BYTES:
        raise ValueError(f"ZIP exceeds {MAX_ZIP_BYTES} bytes")
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        archive.infolist()
    patch = {
        "version": version, "filename": asset["name"], "downloadUrls": [url],
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    if source_tag:
        page = github_repo_url(release.get("html_url"))
        if not page or page[0] != source[0] or not page[1].startswith("releases/tag/"):
            raise ValueError("Invalid GitHub release page URL")
        patch["sourceUrl"] = release["html_url"]
    description = clean_description(release.get("body"))
    if description:
        patch["description"] = description
    return patch


def fetch_nexus_mods(ids):
    """Return one response indexed by integer Nexus mod ID."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    entries = ", ".join(f'{{ gameDomain: "probablystolen", modId: {mod_id} }}' for mod_id in wanted)
    query = (
        f"query {{ legacyModsByDomain(ids: [{entries}]) "
        "{ nodes { modId name version summary description updatedAt } } }"
    )
    response = request_json(
        "https://api.nexusmods.com/v2/graphql",
        data=json.dumps({"query": query}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    if not isinstance(response, dict) or response.get("errors"):
        raise ValueError("Nexus returned a GraphQL error")
    nodes = response["data"]["legacyModsByDomain"]["nodes"]
    if not isinstance(nodes, list):
        raise ValueError("Nexus did not return a mod list")
    wanted_set = set(wanted)
    return {
        mod_id: node for node in nodes if isinstance(node, dict)
        and (mod_id := timestamp(node.get("modId"))) is not None and mod_id in wanted_set
    }


def nexus_update(mod, remote, mod_id):
    """Return replacement fields or an empty dict. Never mutate mod."""
    version = remote.get("version")
    if not is_newer_version(version, mod.get("version")):
        return {}
    patch = {"version": version.strip()}
    if mod.get("downloadMode") == "webpage":
        patch["downloadPageUrl"] = f"https://www.nexusmods.com/probablystolen/mods/{mod_id}?tab=files"
    description = clean_description(remote.get("description"), bbcode=True) or clean_description(remote.get("summary"), bbcode=True)
    if description:
        patch["description"] = description
    updated_at = remote.get("updatedAt")
    if isinstance(updated_at, str) and updated_at.strip():
        patch["remoteUpdatedAt"] = updated_at.strip()
    return patch


def timestamp(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value > 0 else None
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value) or None
    return None


def fetch_steam_mods(ids):
    """Return one response indexed by string published file ID."""
    fields = {"itemcount": len(ids)}
    fields.update({f"publishedfileids[{index}]": file_id for index, file_id in enumerate(ids)})
    response = request_json(
        "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/",
        data=urllib.parse.urlencode(fields).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    records = response["response"]["publishedfiledetails"]
    if not isinstance(records, list):
        raise ValueError("Steam did not return a workshop item list")
    return {
        file_id: record for record in records
        if isinstance(record, dict) and timestamp(record.get("result")) == 1
        and (file_id := str(record.get("publishedfileid"))) in ids
    }


def steam_version(title, description):
    label = r"(?:version|版本)\s*[:：=]?\s*"
    marked = rf"(?<![\w.])(?:{label}[vV]?|[vV])\s*({VERSION})(?![\w.]|[-+][A-Za-z0-9])"
    matches = re.findall(marked, title, flags=re.I) if isinstance(title, str) else []
    if matches:
        return matches[0] if len(set(matches)) == 1 else None
    if isinstance(description, str):
        for line in description.splitlines()[:8]:
            if re.match(r"^\s*(?:version history|changelog|change log|更新日志|历史版本)\b", line, flags=re.I):
                break
            match = re.fullmatch(rf"\s*(?:current\s+|当前\s*)?{marked}\s*", line, flags=re.I)
            if match:
                return match[1]
    return None


def steam_update(mod, remote, file_id, *, init_timestamps=False):
    """Return replacement fields or an empty dict. Never mutate mod."""
    if timestamp(remote.get("result")) != 1:
        return {}
    old_time = timestamp(mod.get("steamUpdatedAt"))
    new_time = timestamp(remote.get("time_updated"))
    description = clean_description(remote.get("description"), bbcode=True)
    version = steam_version(remote.get("title"), description)
    version_changed = is_newer_version(version, mod.get("version"))
    time_changed = old_time is not None and new_time is not None and new_time > old_time
    if not version_changed and not time_changed:
        if init_timestamps and old_time is None and new_time is not None:
            return {"steamUpdatedAt": new_time}
        return {}
    patch = {}
    if version_changed:
        patch["version"] = version
    if new_time is not None and (old_time is None or new_time > old_time):
        patch["steamUpdatedAt"] = new_time
    if description and description != mod.get("description"):
        patch["description"] = description
    if mod.get("downloadMode") == "webpage":
        patch["downloadPageUrl"] = f"https://steamcommunity.com/sharedfiles/filedetails/?id={file_id}"
    return patch


def fetch_or_skip(scope, fetch, key):
    try:
        return fetch(key)
    except SOURCE_ERRORS as exc:
        warning(scope, exc)
        return None


def classify(mod):
    github = github_source(mod)
    if github:
        return "GitHub", *github
    nexus = nexus_id(mod)
    if nexus is not None:
        return "Nexus", nexus, None
    steam = steam_id(mod)
    if steam is not None:
        return "Steam", steam, None
    raise ValueError("Unsupported source URL")


def sync_index(index, *, verbose=False, init_timestamps=False):
    """Apply source patches in memory and return the changed mod IDs."""
    entries = []
    github_counts = {}
    nexus_ids, steam_ids = set(), set()
    for mod in index["mods"]:
        try:
            source, key, tag = classify(mod)
        except SOURCE_ERRORS as exc:
            warning(mod.get("id", "index entry"), exc)
            continue
        entries.append((mod, source, key, tag))
        if source == "GitHub":
            github_counts[key] = github_counts.get(key, 0) + 1
        elif source == "Nexus":
            nexus_ids.add(key)
        else:
            steam_ids.add(key)

    nexus = fetch_or_skip("Nexus", fetch_nexus_mods, sorted(nexus_ids)) if nexus_ids else {}
    steam = fetch_or_skip("Steam", fetch_steam_mods, sorted(steam_ids)) if steam_ids else {}
    releases = {}
    updated = []
    for mod, source, key, tag in entries:
        mod_id = mod["id"]
        old_version = mod.get("version")
        try:
            if source == "GitHub":
                if key not in releases:
                    releases[key] = fetch_or_skip(f"GitHub {key}", fetch_github_releases, key)
                if releases[key] is None:
                    continue
                patch = github_update(mod, releases[key], source_tag=tag, shared_repo=github_counts[key] > 1)
            else:
                records = nexus if source == "Nexus" else steam
                if records is None:
                    continue
                if key not in records:
                    warning(mod_id, f"{source} did not return a record for {key}")
                    continue
                if source == "Nexus":
                    patch = nexus_update(mod, records[key], key)
                else:
                    patch = steam_update(mod, records[key], key, init_timestamps=init_timestamps)
        except SOURCE_ERRORS as exc:
            warning(mod_id, exc)
            continue

        if patch:
            mod.update(patch)
            updated.append(mod_id)
            print(f"Updated {mod_id} ({source}) {old_version} -> {mod.get('version')} [{', '.join(patch)}]")
        elif verbose:
            print(f"No update for {mod_id} ({source}, {old_version})")
    return updated


def write_index(path, index):
    temporary = f"{path}.{os.getpid()}.tmp"
    stream = open(temporary, "x", encoding="utf-8", newline="\n")
    try:
        with stream:
            json.dump(index, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", default="workshop-index.json")
    parser.add_argument("--dry-run", action="store_true", help="Report updates without writing the index")
    parser.add_argument("--verbose", action="store_true", help="Also report checked mods without an update")
    parser.add_argument("--init-timestamps", action="store_true", help="Record first Steam timestamps")
    args = parser.parse_args(argv)

    try:
        with open(args.index, encoding="utf-8") as stream:
            index = json.load(stream)
        if not isinstance(index, dict) or not isinstance(index.get("mods"), list) or any(
            not isinstance(mod, dict) or not isinstance(mod.get("id"), str) for mod in index["mods"]
        ):
            raise ValueError("Expected an index object with a mods array containing mod IDs")
        updated = sync_index(index, verbose=args.verbose, init_timestamps=args.init_timestamps)
        if updated and not args.dry_run:
            write_index(args.index, index)
    except (OSError, ValueError) as exc:
        warning(args.index, exc)
        return 1

    print(f"{'Dry run: would update' if args.dry_run else 'Updated'} {len(updated)} of {len(index['mods'])} mods.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
