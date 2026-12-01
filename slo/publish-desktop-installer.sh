#!/usr/bin/env bash
# publish-desktop-installer.sh — publish Slo Desktop release files and the release manifest.
#
# WHAT IT DOES (read before running):
#   publish --version vX.Y.Z --artifacts-dir DIR [--dry-run]
#     Selects the spec 4.2 file names in DIR. Every other file, including electron-builder
#     byproducts (*.yml, *.blockmap, sub-directories), is ignored and never uploaded.
#     Refuses a published version (exit 4) before any upload, uploads each file, reads it back
#     and compares sha256 and bytes (exit 5), deploys the downloads Worker (R2 remote mode only),
#     then writes desktop/releases.json last. The manifest is written only if it is unchanged
#     since publish started (exit 7).
#   deploy-worker [--dry-run]
#     Runs `wrangler deploy` for slo-desktop/downloads-worker/ with the zone id from
#     CLOUDFLARE_ZONE_ID. Idempotent; repairs the Worker without publishing a version.
#   set-latest --version vX.Y.Z [--dry-run]
#     Points latest at a listed version (rollback or roll forward). Nothing else changes.
#   verify-downloads --version vX.Y.Z [--base-url https://get-slo.sh]
#     Read-only public check over HTTP, no credentials: the page, the manifest, every file of
#     the version, and every latest/<alias> redirect when the version is latest (exit 8 on
#     any mismatch).
#
# STORE MODES (exactly one):
#   Directory store   SLO_DESKTOP_STORE_DIR=DIR. Keys are relative paths under DIR. No
#                     credentials. Setting Cloudflare credentials at the same time is exit 3.
#   R2 store          default. Objects go through `$WRANGLER r2 object put|get <bucket>/<key>`
#                     with --remote. Needs CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN.
#                     SLO_DESKTOP_WRANGLER_LOCAL=1 passes --local instead; credentials are then
#                     not required and deploy-worker is skipped (local end-to-end runs only).
#                     Every r2 call passes --config downloads-worker/wrangler.jsonc, so local
#                     objects land in the same state directory `wrangler dev` reads there.
#
# CREDENTIALS (R2 mode; same names as deploy-install-worker.sh):
#   CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN
#       CI keeps the desktop token in its own variable, SLO_DESKTOP_CLOUDFLARE_API_TOKEN, and
#       exports it as CLOUDFLARE_API_TOKEN in the desktop jobs only.
#       Token permissions: Account -> Workers R2 Storage: Edit; Account -> Workers Scripts:
#       Edit; Zone get-slo.sh -> Workers Routes: Edit.
#   CLOUDFLARE_ZONE_ID
#       Zone id for the Worker route. No account-wide Zone:Read is needed.
#   Tokens are read from the environment only. They are never printed or written to disk.
#
# OPTIONAL env:
#   SLO_DESKTOP_BUCKET      R2 bucket                       (default: slo-desktop)
#   SLO_DESKTOP_HOSTNAME    default verify-downloads host   (default: get-slo.sh; the route is fixed in wrangler.jsonc)
#   WRANGLER                wrangler binary                 (default: slo-desktop/node_modules/.bin/wrangler)
#   CI_COMMIT_SHA           commit recorded in the manifest (default: git HEAD of this checkout)
#
# MANUAL PUBLISHES: CI runs publish-desktop and rollback-desktop-latest under resource_group
# slo-desktop-release, which serializes them. A manual R2 publish outside CI is discouraged:
# the manifest re-read (exit 7) narrows the race but cannot close it, since R2 has no
# compare-and-swap through wrangler.
#
# EXIT CODES: 0 done or dry run planned; 1 unexpected failure; 2 usage or invalid files;
#   3 missing or conflicting configuration; 4 version already published; 5 read-back
#   mismatch; 6 version not listed; 7 manifest changed since publish started; 8 public check failed.
set -euo pipefail

SCRIPT_NAME="publish-desktop-installer"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$SCRIPT_DIR/../slo-desktop"
DOWNLOADS_WORKER_DIR="$DESKTOP_DIR/downloads-worker"
WRANGLER_BIN="${WRANGLER:-$DESKTOP_DIR/node_modules/.bin/wrangler}"
BUCKET="${SLO_DESKTOP_BUCKET:-slo-desktop}"
DESKTOP_HOSTNAME="${SLO_DESKTOP_HOSTNAME:-get-slo.sh}"
MANIFEST_KEY="desktop/releases.json"
MAX_UPLOAD_BYTES=$((300 * 1024 * 1024))
# Written into downloads-worker/wrangler.jsonc; deploy-worker substitutes CLOUDFLARE_ZONE_ID in a copy.
ZONE_PLACEHOLDER="__CLOUDFLARE_ZONE_ID__"

VERSION=""
ARTIFACTS_DIR=""
BASE_URL=""
DRY_RUN="0"
STORE_MODE=""
STORE_DIR=""
WRANGLER_LOCATION_FLAG=""
TMP_DIR=""
LOCK_DIR=""
RENDERED_WORKER_CONFIG=""
SELECTED_PLATFORMS=()
SELECTED_PATHS=()

# The one error line this script prints for a failure. Exits with the given code.
fail() {
    local exit_code="$1"
    shift
    printf '%s: %s\n' "$SCRIPT_NAME" "$*" >&2
    exit "$exit_code"
}

log() { printf '→ %s\n' "$*" >&2; }

show_wrangler_log() {
    # show_wrangler_log LOG_FILE: the tail of a failed wrangler call, so CI shows why it failed.
    # wrangler never prints the API token; the token is not passed on its command line either.
    printf '%s\n' "--- wrangler output (last 40 lines) ---" >&2
    tail -n 40 "$1" >&2 || true
}

cleanup() {
    if [ -n "$LOCK_DIR" ]; then
        rmdir "$LOCK_DIR" 2>/dev/null || true
    fi
    if [ -n "$RENDERED_WORKER_CONFIG" ]; then
        rm -f "$RENDERED_WORKER_CONFIG"
    fi
    if [ -n "$TMP_DIR" ]; then
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT

usage() {
    cat <<'USAGE'
usage: publish-desktop-installer.sh SUBCOMMAND [options]
  publish          --version vX.Y.Z --artifacts-dir DIR [--dry-run]
  deploy-worker    [--dry-run]
  set-latest       --version vX.Y.Z [--dry-run]
  verify-downloads --version vX.Y.Z [--base-url https://get-slo.sh]
USAGE
}

# The manifest arithmetic and hashing live in one embedded Python helper (python3 is the
# JSON and SemVer tool, as in deploy-install-worker.sh). Each command exits with this
# script's exit-code contract and prints its one error line itself.
read -r -d '' PYTHON_HELPER <<'PY' || true
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, NoReturn

PROGRAM: str = "publish-desktop-installer"
MANIFEST_SCHEMA_VERSION: int = 1
# Strict SemVer with a v prefix, same grammar as deploy-install-worker.sh.
SEMVER_TAG = re.compile(
    r"v(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?P<prerelease>-(?:(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)\.)*"
    r"(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))?"
)


def fail(*, exit_code: int, reason: str) -> NoReturn:
    """Print the one error line for this script and exit with the contract code."""
    print(f"{PROGRAM}: {reason}", file=sys.stderr)
    raise SystemExit(exit_code)


def ensure_strict_tag(*, tag: str) -> None:
    """Reject anything that is not a strict SemVer tag with a v prefix (exit 2)."""
    if SEMVER_TAG.fullmatch(tag) is None:
        fail(exit_code=2, reason=f"not a strict SemVer tag: {tag}")


def precedence_key(*, tag: str) -> tuple[int, int, int, int]:
    """Order a tag by its numbers; a release sorts above a prerelease with the same numbers.

    Prerelease identifiers are not compared. Two prereleases with equal numbers are equal,
    so neither one ever moves latest past the other.
    """
    ensure_strict_tag(tag=tag)
    match = SEMVER_TAG.fullmatch(tag)
    assert match is not None
    release_rank: int = 1 if match.group("prerelease") is None else 0
    return (int(match.group("major")), int(match.group("minor")), int(match.group("patch")), release_rank)


def is_release_tag(*, tag: str) -> bool:
    """Return True when the tag has no prerelease suffix."""
    return precedence_key(tag=tag)[3] == 1


def promotes_latest(*, current_latest: str | None, version: str) -> bool:
    """Return True when a new version becomes latest (spec 4.3).

    With no latest yet, the first listed version becomes latest, prerelease or not: the
    manifest schema has no null latest, and the Worker's parser rejects one. Otherwise only
    a release that is higher than the current latest moves latest; a prerelease or an older
    patch is listed only.
    """
    if current_latest is None:
        return True
    if not is_release_tag(tag=version):
        return False
    return precedence_key(tag=version) > precedence_key(tag=current_latest)


def hash_file(*, path: Path) -> tuple[str, int]:
    """Return the lowercase sha256 hex digest and the byte count of a file."""
    digest = hashlib.sha256()
    size: int = 0
    with path.open("rb") as handle:
        while True:
            chunk: bytes = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def load_manifest(*, path: Path) -> dict[str, Any] | None:
    """Parse a manifest snapshot. An empty file means nothing is published yet."""
    text: str = path.read_text()
    if not text.strip():
        return None
    try:
        manifest: dict[str, Any] = json.loads(text)
    except json.JSONDecodeError:
        fail(exit_code=1, reason="release manifest is not valid JSON")
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        fail(exit_code=1, reason="release manifest has an unsupported schema_version")
    return manifest


def file_record(*, version: str, path: Path) -> dict[str, Any]:
    """Describe one uploaded file as the manifest stores it (spec 4.3)."""
    sha256, size = hash_file(path=path)
    return {"path": f"desktop/{version}/{path.name}", "sha256": sha256, "bytes": size}


def build_manifest(
    *,
    current: dict[str, Any] | None,
    version: str,
    commit: str,
    published_at: str,
    files: dict[str, Path],
) -> dict[str, Any]:
    """Return the manifest with one new, never-changed version entry added.

    Exit 4 when the version is already listed; nothing is computed from the files then.
    """
    manifest: dict[str, Any] = (
        copy.deepcopy(current)
        if current is not None
        else {"schema_version": MANIFEST_SCHEMA_VERSION, "latest": None, "versions": {}}
    )
    versions: dict[str, Any] = manifest["versions"]
    if version in versions:
        fail(exit_code=4, reason=f"version {version} is already published; nothing written")
    versions[version] = {
        "published_at": published_at,
        "commit": commit,
        "files": {
            platform: file_record(version=version, path=path) for platform, path in files.items()
        },
    }
    if promotes_latest(current_latest=manifest["latest"], version=version):
        manifest["latest"] = version
    return manifest


def set_latest(*, current: dict[str, Any] | None, version: str) -> dict[str, Any]:
    """Return the manifest with latest pointed at a listed version (exit 6 if not listed)."""
    if current is None or version not in current["versions"]:
        fail(exit_code=6, reason=f"version {version} is not listed in the release manifest")
    manifest: dict[str, Any] = copy.deepcopy(current)
    manifest["latest"] = version
    return manifest


def parse_file_specs(*, specs: list[str]) -> dict[str, Path]:
    """Parse PLATFORM=PATH arguments into a platform-key to path mapping."""
    files: dict[str, Path] = {}
    for spec in specs:
        platform, separator, path_text = spec.partition("=")
        if not separator or not platform or not path_text:
            fail(exit_code=2, reason=f"expected PLATFORM=PATH, got: {spec}")
        files[platform] = Path(path_text)
    return files


def write_json(*, manifest: dict[str, Any], out_path: Path) -> None:
    """Write the manifest as stable, indented JSON."""
    out_path.write_text(json.dumps(manifest, indent=2) + "\n")


PUBLIC_ALIASES: dict[str, str] = {
    "macos": "macos-arm64",
    "linux": "linux-x86_64-appimage",
    "deb": "linux-x86_64-deb",
}
PUBLIC_TIMEOUT_SECONDS: float = 300.0
# Cloudflare's bot checks can refuse urllib's default agent, so the check names itself.
PUBLIC_USER_AGENT: str = "slo-publish-desktop-installer/1 (verify-downloads)"


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Turns a redirect into an HTTPError so its status and Location can be asserted."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def public_get(*, url: str) -> tuple[int, str, bytes]:
    """GET one public URL without following redirects; return (status, Location, body)."""
    opener = urllib.request.build_opener(NoRedirectHandler)
    request = urllib.request.Request(url, headers={"User-Agent": PUBLIC_USER_AGENT})
    try:
        with opener.open(request, timeout=PUBLIC_TIMEOUT_SECONDS) as response:
            return response.status, "", response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Location", ""), error.read()
    except urllib.error.URLError as error:
        fail(exit_code=8, reason=f"GET {url} failed: {error.reason}")
    except OSError as error:
        # A timeout or a connection reset while reading the body is a public-check failure too.
        fail(exit_code=8, reason=f"GET {url} failed: {error}")


def check_public_file(*, base_url: str, record: dict[str, Any]) -> None:
    """Download one file of a version and compare its sha256 and bytes with the manifest."""
    url: str = f"{base_url}/{record['path']}"
    status, _location, body = public_get(url=url)
    if status != 200:
        fail(exit_code=8, reason=f"GET {url} returned HTTP {status}")
    if hashlib.sha256(body).hexdigest() != record["sha256"] or len(body) != record["bytes"]:
        fail(exit_code=8, reason=f"{url} does not match the manifest sha256 or bytes")


def check_latest_aliases(*, base_url: str, files: dict[str, Any]) -> int:
    """Check each latest/<alias> redirect: 302 to the file when the platform has one, else 404.

    Returns the number of aliases that redirected to a checked file.
    """
    checked: int = 0
    for alias, platform in PUBLIC_ALIASES.items():
        url: str = f"{base_url}/desktop/latest/{alias}"
        status, location, _body = public_get(url=url)
        record: dict[str, Any] | None = files.get(platform)
        if record is None:
            if status != 404:
                fail(exit_code=8, reason=f"{url} should be 404 without a {platform} file, got HTTP {status}")
            continue
        expected_location: str = f"/{record['path']}"
        if status != 302 or location not in (expected_location, f"{base_url}{expected_location}"):
            fail(
                exit_code=8,
                reason=f"{url} should redirect to {expected_location}, got HTTP {status} {location!r}",
            )
        check_public_file(base_url=base_url, record=record)
        checked += 1
    return checked


def verify_public(*, version: str, base_url: str) -> None:
    """Check the public download surface for one listed version (spec 4.5, verify-downloads).

    Exit 6 when the manifest does not list the version; exit 8 on any public mismatch.
    """
    base: str = base_url.rstrip("/")
    page_url: str = f"{base}/desktop"
    status, _location, page = public_get(url=page_url)
    if status != 200 or version.encode() not in page:
        fail(exit_code=8, reason=f"{page_url} does not show {version} (HTTP {status})")
    manifest_url: str = f"{base}/desktop/releases.json"
    status, _location, manifest_text = public_get(url=manifest_url)
    if status != 200:
        fail(exit_code=8, reason=f"GET {manifest_url} returned HTTP {status}")
    try:
        manifest: dict[str, Any] = json.loads(manifest_text)
    except json.JSONDecodeError:
        fail(exit_code=8, reason=f"{manifest_url} is not valid JSON")
    entry: dict[str, Any] | None = manifest.get("versions", {}).get(version)
    if entry is None:
        fail(exit_code=6, reason=f"version {version} is not listed in releases.json")
    for record in entry["files"].values():
        check_public_file(base_url=base, record=record)
    alias_count: int = 0
    if manifest.get("latest") == version:
        alias_count = check_latest_aliases(base_url=base, files=entry["files"])
    print(
        f"verified {version}: page, releases.json, {len(entry['files'])} file(s), "
        f"{alias_count} latest alias(es)"
    )


def build_parser() -> argparse.ArgumentParser:
    """Declare the helper commands and their named options."""
    parser = argparse.ArgumentParser(prog=PROGRAM)
    commands = parser.add_subparsers(dest="command", required=True)

    check_tag = commands.add_parser("check-tag")
    check_tag.add_argument("--version", required=True)

    hash_command = commands.add_parser("hash")
    hash_command.add_argument("--path", required=True, type=Path)

    build = commands.add_parser("build-manifest")
    build.add_argument("--current", required=True, type=Path)
    build.add_argument("--version", required=True)
    build.add_argument("--commit", required=True)
    build.add_argument("--published-at", required=True)
    build.add_argument("--file", action="append", required=True, dest="file_specs")
    build.add_argument("--out", required=True, type=Path)

    latest = commands.add_parser("set-latest")
    latest.add_argument("--current", required=True, type=Path)
    latest.add_argument("--version", required=True)
    latest.add_argument("--out", required=True, type=Path)

    verify = commands.add_parser("verify-public")
    verify.add_argument("--version", required=True)
    verify.add_argument("--base-url", required=True)
    return parser


def main(*, argv: list[str]) -> int:
    """Run one helper command and return its exit status."""
    arguments: argparse.Namespace = build_parser().parse_args(argv)
    if arguments.command == "check-tag":
        ensure_strict_tag(tag=arguments.version)
        return 0
    if arguments.command == "hash":
        sha256, size = hash_file(path=arguments.path)
        print(f"{sha256} {size}")
        return 0
    if arguments.command == "build-manifest":
        manifest: dict[str, Any] = build_manifest(
            current=load_manifest(path=arguments.current),
            version=arguments.version,
            commit=arguments.commit,
            published_at=arguments.published_at,
            files=parse_file_specs(specs=arguments.file_specs),
        )
        write_json(manifest=manifest, out_path=arguments.out)
        return 0
    if arguments.command == "set-latest":
        latest_manifest: dict[str, Any] = set_latest(
            current=load_manifest(path=arguments.current),
            version=arguments.version,
        )
        write_json(manifest=latest_manifest, out_path=arguments.out)
        return 0
    if arguments.command == "verify-public":
        verify_public(version=arguments.version, base_url=arguments.base_url)
        return 0
    return 2


raise SystemExit(main(argv=sys.argv[1:]))
PY

python_helper() { python3 -I -c "$PYTHON_HELPER" "$@"; }

parse_options() {
    # Named options only. An option without a value, or an unknown option, is exit 2.
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --version | --artifacts-dir | --base-url)
                [ "$#" -ge 2 ] || fail 2 "option $1 needs a value"
                case "$1" in
                    --version) VERSION="$2" ;;
                    --artifacts-dir) ARTIFACTS_DIR="$2" ;;
                    --base-url) BASE_URL="$2" ;;
                esac
                shift 2
                ;;
            --dry-run)
                DRY_RUN="1"
                shift
                ;;
            *) fail 2 "unknown option: $1" ;;
        esac
    done
}

require_option() {
    # require_option NAME VALUE: a usage error (exit 2) when a required option is empty.
    [ -n "$2" ] || fail 2 "missing required option $1"
}

require_tag() {
    # Exits 2 through the helper when the tag is not strict SemVer.
    python_helper check-tag --version "$1"
}

source_commit() {
    printf '%s' "${CI_COMMIT_SHA:-$(git -C "$SCRIPT_DIR" rev-parse HEAD 2>/dev/null || printf 'unknown')}"
}

expected_file_name() {
    # expected_file_name PLATFORM_KEY APP_VERSION: the spec 4.2 file name for one platform.
    local platform="$1" app_version="$2"
    case "$platform" in
        macos-arm64) printf 'slo-desktop-%s-macos-arm64.dmg' "$app_version" ;;
        linux-x86_64-appimage) printf 'slo-desktop-%s-linux-x86_64.AppImage' "$app_version" ;;
        linux-x86_64-deb) printf 'slo-desktop-%s-linux-amd64.deb' "$app_version" ;;
        *) fail 1 "no file name is defined for platform $platform" ;;
    esac
}

select_release_files() {
    # Fills SELECTED_PLATFORMS and SELECTED_PATHS in parallel. Linux files are required;
    # the macOS dmg is optional. Only the expected names are considered (exit 2 otherwise).
    local app_version="${VERSION#v}" platform name path size
    [ -d "$ARTIFACTS_DIR" ] || fail 2 "artifacts directory not found: $ARTIFACTS_DIR"
    for platform in linux-x86_64-appimage linux-x86_64-deb macos-arm64; do
        name="$(expected_file_name "$platform" "$app_version")"
        path="$ARTIFACTS_DIR/$name"
        if [ ! -f "$path" ]; then
            if [ "$platform" = "macos-arm64" ]; then
                continue
            fi
            fail 2 "missing required file: $name"
        fi
        [ -s "$path" ] || fail 2 "empty file: $name"
        size="$(wc -c <"$path" | tr -d ' ')"
        [ "$size" -le "$MAX_UPLOAD_BYTES" ] || fail 2 "file exceeds the 300 MB upload limit: $name"
        SELECTED_PLATFORMS+=("$platform")
        SELECTED_PATHS+=("$path")
    done
}

release_file_key() {
    # release_file_key SOURCE_PATH: the store key of one selected file under this version.
    printf 'desktop/%s/%s' "$VERSION" "$(basename "$1")"
}

resolve_store_mode() {
    # Sets STORE_MODE to "directory" or "r2". Exit 3 on conflicting or missing configuration.
    if [ -n "${SLO_DESKTOP_STORE_DIR:-}" ]; then
        if [ -n "${CLOUDFLARE_API_TOKEN:-}" ] || [ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ]; then
            fail 3 "SLO_DESKTOP_STORE_DIR and Cloudflare credentials are both set; unset one store mode"
        fi
        STORE_MODE="directory"
        STORE_DIR="$SLO_DESKTOP_STORE_DIR"
        return 0
    fi
    STORE_MODE="r2"
    if [ "${SLO_DESKTOP_WRANGLER_LOCAL:-0}" = "1" ]; then
        WRANGLER_LOCATION_FLAG="--local"
    else
        WRANGLER_LOCATION_FLAG="--remote"
        [ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ] || fail 3 "set CLOUDFLARE_ACCOUNT_ID for R2 mode"
        [ -n "${CLOUDFLARE_API_TOKEN:-}" ] || fail 3 "set CLOUDFLARE_API_TOKEN for R2 mode"
    fi
    require_wrangler
}

store_put_file() {
    # store_put_file KEY SOURCE_FILE: overwrites. Directory writes are a copy then a rename.
    local key="$1" source_file="$2" destination
    if [ "$STORE_MODE" = "directory" ]; then
        destination="$STORE_DIR/$key"
        mkdir -p "$(dirname "$destination")" || fail 1 "cannot create store directory for $key"
        cp "$source_file" "$destination.partial.$$" || fail 1 "cannot copy $source_file into the store"
        mv "$destination.partial.$$" "$destination" || fail 1 "cannot move $key into place"
        return 0
    fi
    if ! "$WRANGLER_BIN" r2 object put "$BUCKET/$key" --file "$source_file" "$WRANGLER_LOCATION_FLAG" \
        --config "$DOWNLOADS_WORKER_DIR/wrangler.jsonc" >"$TMP_DIR/wrangler-put.log" 2>&1; then
        show_wrangler_log "$TMP_DIR/wrangler-put.log"
        fail 1 "wrangler could not upload $key to R2"
    fi
}

store_get_file() {
    # store_get_file KEY DESTINATION: returns 1 when the object does not exist.
    local key="$1" destination="$2" log_file
    if [ "$STORE_MODE" = "directory" ]; then
        [ -f "$STORE_DIR/$key" ] || return 1
        cp "$STORE_DIR/$key" "$destination" || fail 1 "cannot read $key from the store"
        return 0
    fi
    log_file="$TMP_DIR/wrangler-get.log"
    if "$WRANGLER_BIN" r2 object get "$BUCKET/$key" --file "$destination" "$WRANGLER_LOCATION_FLAG" \
        --config "$DOWNLOADS_WORKER_DIR/wrangler.jsonc" >"$log_file" 2>&1; then
        return 0
    fi
    # Only wrangler's exact missing-key error means "no object". Anything else (auth, missing
    # bucket, network) must fail: reading it as "no manifest" would publish a manifest that
    # drops every listed version.
    if grep -Fq 'The specified key does not exist.' "$log_file"; then
        return 1
    fi
    show_wrangler_log "$log_file"
    fail 1 "wrangler could not read $key from R2"
}

file_fingerprint() {
    # Prints "<sha256> <bytes>" for one file.
    python_helper hash --path "$1"
}

upload_and_read_back() {
    # upload_and_read_back KEY SOURCE_FILE: exit 5 unless the stored bytes match the source.
    local key="$1" source_file="$2" readback="$TMP_DIR/readback" stored_fingerprint source_fingerprint
    store_put_file "$key" "$source_file"
    if ! store_get_file "$key" "$readback"; then
        fail 5 "read-back found no object for $key"
    fi
    # Plain assignments, so a failed hash stops the script (set -e) instead of comparing two
    # empty strings as equal.
    stored_fingerprint="$(file_fingerprint "$readback")"
    source_fingerprint="$(file_fingerprint "$source_file")"
    if [ "$stored_fingerprint" != "$source_fingerprint" ]; then
        fail 5 "read-back sha256 or bytes differ for $key"
    fi
}

snapshot_manifest() {
    # snapshot_manifest OUT: the current manifest, or an empty file when nothing is published.
    local out="$1"
    if ! store_get_file "$MANIFEST_KEY" "$out"; then
        : >"$out"
    fi
}

acquire_store_lock() {
    # Directory store only: the lock makes the manifest re-read and its write one step.
    # R2 has no equivalent here; CI's resource_group serializes R2 publishes.
    # LOCK_DIR is set only once this run holds the lock, so cleanup never removes another
    # publisher's lock.
    local lock_path="$STORE_DIR/.manifest.lock" attempts=0
    mkdir -p "$STORE_DIR" || fail 1 "cannot create store directory $STORE_DIR"
    until mkdir "$lock_path" 2>/dev/null; do
        attempts=$((attempts + 1))
        if [ "$attempts" -ge 600 ]; then
            fail 1 "store lock $lock_path is held; remove it only if no publish is running"
        fi
        sleep 0.1
    done
    LOCK_DIR="$lock_path"
}

write_manifest_if_unchanged() {
    # write_manifest_if_unchanged SNAPSHOT CANDIDATE: exit 7 when the manifest changed since
    # the snapshot was taken. The manifest is always written last.
    local snapshot="$1" candidate="$2" reread="$TMP_DIR/manifest-reread.json"
    if [ "$STORE_MODE" = "directory" ]; then
        acquire_store_lock
    fi
    if ! store_get_file "$MANIFEST_KEY" "$reread"; then
        : >"$reread"
    fi
    if ! cmp -s "$snapshot" "$reread"; then
        fail 7 "$MANIFEST_KEY changed since publish started; nothing written, re-run after checking it"
    fi
    store_put_file "$MANIFEST_KEY" "$candidate"
}

build_candidate_manifest() {
    # build_candidate_manifest SNAPSHOT OUT: exit 4 before any upload when the version is listed.
    local snapshot="$1" out="$2" index=0 file_arguments=()
    while [ "$index" -lt "${#SELECTED_PLATFORMS[@]}" ]; do
        file_arguments+=(--file "${SELECTED_PLATFORMS[$index]}=${SELECTED_PATHS[$index]}")
        index=$((index + 1))
    done
    python_helper build-manifest \
        --current "$snapshot" \
        --version "$VERSION" \
        --commit "$(source_commit)" \
        --published-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        --out "$out" \
        "${file_arguments[@]}"
}

print_plan() {
    local index=0
    log "plan: publish $VERSION to the $STORE_MODE store, nothing is written in a dry run"
    while [ "$index" -lt "${#SELECTED_PLATFORMS[@]}" ]; do
        log "  ${SELECTED_PLATFORMS[$index]} -> $(release_file_key "${SELECTED_PATHS[$index]}")"
        index=$((index + 1))
    done
}

cmd_publish() {
    require_option --version "$VERSION"
    require_option --artifacts-dir "$ARTIFACTS_DIR"
    require_tag "$VERSION"
    select_release_files
    resolve_store_mode
    require_publish_worker_configuration
    ensure_tmp_dir
    local snapshot="$TMP_DIR/manifest-before.json"
    local candidate="$TMP_DIR/manifest-after.json"
    local index=0
    snapshot_manifest "$snapshot"
    build_candidate_manifest "$snapshot" "$candidate"
    if [ "$DRY_RUN" = "1" ]; then
        print_plan
        cat "$candidate"
        return 0
    fi
    while [ "$index" -lt "${#SELECTED_PLATFORMS[@]}" ]; do
        upload_and_read_back "$(release_file_key "${SELECTED_PATHS[$index]}")" "${SELECTED_PATHS[$index]}"
        index=$((index + 1))
    done
    deploy_worker_after_uploads
    write_manifest_if_unchanged "$snapshot" "$candidate"
    cat "$candidate"
}

cmd_set_latest() {
    require_option --version "$VERSION"
    require_tag "$VERSION"
    resolve_store_mode
    ensure_tmp_dir
    local snapshot="$TMP_DIR/manifest-before.json"
    local candidate="$TMP_DIR/manifest-after.json"
    snapshot_manifest "$snapshot"
    python_helper set-latest --current "$snapshot" --version "$VERSION" --out "$candidate"
    if [ "$DRY_RUN" = "1" ]; then
        cat "$candidate"
        return 0
    fi
    write_manifest_if_unchanged "$snapshot" "$candidate"
    cat "$candidate"
}

ensure_tmp_dir() {
    # One work directory per run; cleanup removes it on every exit path.
    if [ -z "$TMP_DIR" ]; then
        TMP_DIR="$(mktemp -d)"
    fi
}

require_wrangler() {
    [ -x "$WRANGLER_BIN" ] || fail 3 "wrangler not found at $WRANGLER_BIN (run npm ci in slo-desktop)"
}

require_zone_id() {
    # The zone id is written into the Worker route, so it must be a plain 32-character hex id.
    local zone_pattern='^[0-9a-f]{32}$'
    [ -n "${CLOUDFLARE_ZONE_ID:-}" ] || fail 3 "set CLOUDFLARE_ZONE_ID for the get-slo.sh Worker route"
    [[ "$CLOUDFLARE_ZONE_ID" =~ $zone_pattern ]] \
        || fail 3 "CLOUDFLARE_ZONE_ID is not a 32-character lowercase hex zone id"
}

require_deploy_credentials() {
    [ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ] || fail 3 "set CLOUDFLARE_ACCOUNT_ID to deploy the Worker"
    [ -n "${CLOUDFLARE_API_TOKEN:-}" ] || fail 3 "set CLOUDFLARE_API_TOKEN to deploy the Worker"
}

require_publish_worker_configuration() {
    # A real publish deploys the Worker after the uploads; fail before the first upload if it cannot.
    if [ "$DRY_RUN" = "1" ] || [ "$STORE_MODE" != "r2" ] || [ "$WRANGLER_LOCATION_FLAG" != "--remote" ]; then
        return 0
    fi
    require_zone_id
}

render_worker_config() {
    # render_worker_config OUT_FILE: wrangler.jsonc with the zone id in place of its placeholder.
    # The copy sits beside the original so wrangler still resolves `main` (src/index.ts).
    local out_file="$1"
    grep -q "$ZONE_PLACEHOLDER" "$DOWNLOADS_WORKER_DIR/wrangler.jsonc" \
        || fail 1 "wrangler.jsonc has no $ZONE_PLACEHOLDER placeholder"
    sed "s/$ZONE_PLACEHOLDER/$CLOUDFLARE_ZONE_ID/" "$DOWNLOADS_WORKER_DIR/wrangler.jsonc" >"$out_file" \
        || fail 1 "cannot write the rendered Worker config"
}

deploy_downloads_worker() {
    # wrangler deploy of slo-desktop/downloads-worker with its zone route. The rendered copy is
    # removed by cleanup on every exit path.
    require_zone_id
    require_wrangler
    RENDERED_WORKER_CONFIG="$DOWNLOADS_WORKER_DIR/.wrangler.deploy.jsonc"
    render_worker_config "$RENDERED_WORKER_CONFIG"
    ensure_tmp_dir
    if ! "$WRANGLER_BIN" deploy --config "$RENDERED_WORKER_CONFIG" >"$TMP_DIR/wrangler-deploy.log" 2>&1; then
        show_wrangler_log "$TMP_DIR/wrangler-deploy.log"
        fail 1 "wrangler deploy of the downloads Worker failed"
    fi
    log "downloads Worker deployed with the route in downloads-worker/wrangler.jsonc"
}

deploy_worker_after_uploads() {
    # R2 remote mode only (spec 4.5). The Worker is deployed before the manifest switch; a local
    # wrangler run has no Cloudflare route to update.
    if [ "$STORE_MODE" = "r2" ] && [ "$WRANGLER_LOCATION_FLAG" = "--remote" ]; then
        deploy_downloads_worker
    fi
}

cmd_deploy_worker() {
    if [ "$DRY_RUN" = "1" ]; then
        # The dry run renders into the work directory: nothing is written beside the Worker.
        require_zone_id
        ensure_tmp_dir
        render_worker_config "$TMP_DIR/wrangler.deploy.jsonc"
        cat "$TMP_DIR/wrangler.deploy.jsonc"
        log "dry run: the config above is what wrangler deploy would use; nothing was deployed"
        return 0
    fi
    require_deploy_credentials
    deploy_downloads_worker
}

cmd_verify_downloads() {
    require_option --version "$VERSION"
    require_tag "$VERSION"
    python_helper verify-public --version "$VERSION" --base-url "${BASE_URL:-https://$DESKTOP_HOSTNAME}"
}

main() {
    local subcommand="${1:-}"
    case "$subcommand" in
        -h | --help)
            usage
            exit 0
            ;;
        publish | deploy-worker | set-latest | verify-downloads)
            shift
            ;;
        *) fail 2 "unknown subcommand: ${subcommand:-<none>}" ;;
    esac
    parse_options "$@"
    case "$subcommand" in
        publish) cmd_publish ;;
        set-latest) cmd_set_latest ;;
        deploy-worker) cmd_deploy_worker ;;
        verify-downloads) cmd_verify_downloads ;;
    esac
}

main "$@"
