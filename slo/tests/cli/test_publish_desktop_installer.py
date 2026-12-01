"""Subprocess contracts for the desktop installer publication script.

Every test runs the real ``publish-desktop-installer.sh`` as a child process against a
real directory store (``SLO_DESKTOP_STORE_DIR``) and real small files under ``tmp_path``.
No script internals are patched; the manifest is read back from disk.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

REPOSITORY_ROOT: Path = Path(__file__).resolve().parents[2]
PUBLISH_SCRIPT: Path = REPOSITORY_ROOT / "publish-desktop-installer.sh"
WORKER_DIRECTORY: Path = REPOSITORY_ROOT.parent / "slo-desktop" / "downloads-worker"
WORKER_PARSER_MODULE: Path = WORKER_DIRECTORY / "src" / "releaseManifest.ts"
TEST_ZONE_ID: str = "0123456789abcdef0123456789abcdef"
PARSER_PROBE: str = (
    "import { readFileSync } from 'node:fs';\n"
    "const { parseReleaseManifest } = await import(process.argv[1]);\n"
    "const result = parseReleaseManifest({ text: readFileSync(process.argv[2], 'utf8') });\n"
    "console.log(JSON.stringify(result.kind === 'manifest'\n"
    "  ? { kind: 'manifest' }\n"
    "  : { kind: 'error', reason: result.error.reason }));\n"
)
MANIFEST_KEY: str = "desktop/releases.json"
LINUX_APPIMAGE_NAME: str = "slo-desktop-{version}-linux-x86_64.AppImage"
LINUX_DEB_NAME: str = "slo-desktop-{version}-linux-amd64.deb"
MAC_DMG_NAME: str = "slo-desktop-{version}-macos-arm64.dmg"


def _write_artifacts(*, artifacts_dir: Path, version: str, include_mac: bool) -> None:
    """Create the expected desktop files for one version with small distinct bytes.

    Args:
        artifacts_dir (Path): Directory that receives the files.
        version (str): App version without the ``v`` prefix, such as ``0.34.0``.
        include_mac (bool): Whether the macOS dmg is produced.
    """
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    names: list[str] = [
        LINUX_APPIMAGE_NAME.format(version=version),
        LINUX_DEB_NAME.format(version=version),
    ]
    if include_mac:
        names.append(MAC_DMG_NAME.format(version=version))
    for name in names:
        (artifacts_dir / name).write_bytes(f"payload of {name}\n".encode())


CLOUDFLARE_VARIABLES: tuple[str, ...] = (
    "CLOUDFLARE_ACCOUNT_ID",
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ZONE_ID",
    "SLO_DESKTOP_WRANGLER_LOCAL",
)


def _run_script(
    *,
    arguments: list[str],
    store_dir: Path | None,
    extra_environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the real publication script with a directory store unless told otherwise.

    Inherited Cloudflare variables are dropped so a developer shell cannot switch the
    run into R2 mode; a test that needs them sets them through extra_environment.

    Args:
        arguments (list[str]): Subcommand and its options.
        store_dir (Path | None): Directory store; None leaves SLO_DESKTOP_STORE_DIR unset.
        extra_environment (dict[str, str] | None): Additional variables for this run.

    Returns:
        subprocess.CompletedProcess[str]: Captured result.
    """
    environment: dict[str, str] = dict(os.environ)
    for name in CLOUDFLARE_VARIABLES:
        environment.pop(name, None)
    environment.pop("SLO_DESKTOP_STORE_DIR", None)
    if store_dir is not None:
        environment["SLO_DESKTOP_STORE_DIR"] = str(store_dir)
    environment.update(extra_environment or {})
    return subprocess.run(
        ["bash", str(PUBLISH_SCRIPT), *arguments],
        cwd=REPOSITORY_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _read_manifest(*, store_dir: Path) -> dict[str, object]:
    """Read and parse the release manifest stored in the directory store.

    Args:
        store_dir (Path): Directory store root.

    Returns:
        dict[str, object]: Parsed manifest JSON.
    """
    manifest_text: str = (store_dir / MANIFEST_KEY).read_text()
    manifest: dict[str, object] = json.loads(manifest_text)
    return manifest


def _snapshot_tree(*, root: Path) -> dict[str, bytes]:
    """Capture every file under a directory as relative path to bytes.

    Args:
        root (Path): Directory to capture; a missing directory yields an empty snapshot.

    Returns:
        dict[str, bytes]: Relative file path to file content.
    """
    if not root.exists():
        return {}
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _sha256(*, path: Path) -> str:
    """Hash a file the way the manifest records it.

    Args:
        path (Path): File to hash.

    Returns:
        str: Lowercase hex sha256.
    """
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestPublishJourney:
    """publish, then set-latest, on a real directory store."""

    def test_publish_lists_version_with_read_back_hashes_and_sets_latest(self, tmp_path: Path) -> None:
        """A complete Linux release is uploaded, listed with real hashes, and becomes latest."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        manifest: dict[str, object] = _read_manifest(store_dir=store)
        assert manifest["schema_version"] == 1
        assert manifest["latest"] == "v0.34.0"
        version_entry: dict[str, object] = manifest["versions"]["v0.34.0"]  # type: ignore[index]
        files: dict[str, dict[str, object]] = version_entry["files"]  # type: ignore[assignment]
        assert set(files) == {"linux-x86_64-appimage", "linux-x86_64-deb"}
        appimage_path: Path = artifacts / LINUX_APPIMAGE_NAME.format(version="0.34.0")
        assert files["linux-x86_64-appimage"]["sha256"] == _sha256(path=appimage_path)
        assert files["linux-x86_64-appimage"]["bytes"] == appimage_path.stat().st_size
        assert files["linux-x86_64-appimage"]["path"] == (
            "desktop/v0.34.0/" + LINUX_APPIMAGE_NAME.format(version="0.34.0")
        )
        assert (store / "desktop/v0.34.0" / LINUX_APPIMAGE_NAME.format(version="0.34.0")).read_bytes() == (
            appimage_path.read_bytes()
        )
        assert "linux-x86_64-appimage" in result.stdout

    def test_set_latest_rolls_back_to_an_earlier_listed_version(self, tmp_path: Path) -> None:
        """set-latest changes only the latest field and accepts any listed version."""
        artifacts_one: Path = tmp_path / "artifacts-one"
        artifacts_two: Path = tmp_path / "artifacts-two"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts_one, version="0.34.0", include_mac=False)
        _write_artifacts(artifacts_dir=artifacts_two, version="0.35.0", include_mac=False)
        for version, artifacts in (("v0.34.0", artifacts_one), ("v0.35.0", artifacts_two)):
            published: subprocess.CompletedProcess[str] = _run_script(
                arguments=["publish", "--version", version, "--artifacts-dir", str(artifacts)],
                store_dir=store,
            )
            assert published.returncode == 0, published.stderr
        before: dict[str, object] = _read_manifest(store_dir=store)
        assert before["latest"] == "v0.35.0"

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["set-latest", "--version", "v0.34.0"],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        after: dict[str, object] = _read_manifest(store_dir=store)
        assert after["latest"] == "v0.34.0"
        assert after["versions"] == before["versions"]


class TestPublishDecisions:
    """Each release rule and exit code is proved by one real process run."""

    def test_publish_with_mac_lists_three_platform_keys(self, tmp_path: Path) -> None:
        """An optional macOS dmg is listed next to both Linux files."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=True)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        files: dict[str, object] = _read_manifest(store_dir=store)["versions"]["v0.34.0"]["files"]  # type: ignore[index]
        assert set(files) == {"macos-arm64", "linux-x86_64-appimage", "linux-x86_64-deb"}

    def test_duplicate_publish_exits_4_and_store_stays_byte_identical(self, tmp_path: Path) -> None:
        """A listed version is refused before any upload, and nothing in the store changes."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        first: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )
        assert first.returncode == 0, first.stderr
        snapshot_before: dict[str, bytes] = _snapshot_tree(root=store)

        second: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert second.returncode == 4
        assert second.stderr.startswith("publish-desktop-installer: ")
        assert _snapshot_tree(root=store) == snapshot_before

    def test_missing_linux_file_exits_2_before_any_upload(self, tmp_path: Path) -> None:
        """A missing required Linux file is a usage error and the store is not created."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        (artifacts / LINUX_DEB_NAME.format(version="0.34.0")).unlink()

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 2
        assert result.stderr.startswith("publish-desktop-installer: ")
        assert not store.exists()

    def test_packaging_byproducts_are_ignored_and_never_uploaded(self, tmp_path: Path) -> None:
        """Only the spec §4.2 file names are published; electron-builder byproducts are left alone."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        (artifacts / "latest-linux.yml").write_text("version: 0.34.0\n")
        (artifacts / "latest-mac.yml").write_text("version: 0.34.0\n")
        (artifacts / "builder-debug.yml").write_text("debug: true\n")
        (artifacts / "slo-desktop-0.34.0-linux-x86_64.AppImage.blockmap").write_bytes(b"blockmap\n")
        for directory_name in ("mac-arm64", "linux-unpacked", ".icon-icns"):
            (artifacts / directory_name).mkdir()
            (artifacts / directory_name / "inner.bin").write_bytes(b"not a release file\n")

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        stored_files: list[str] = sorted(_snapshot_tree(root=store))
        assert stored_files == sorted(
            [
                MANIFEST_KEY,
                f"desktop/v0.34.0/{LINUX_APPIMAGE_NAME.format(version='0.34.0')}",
                f"desktop/v0.34.0/{LINUX_DEB_NAME.format(version='0.34.0')}",
            ]
        )
        files: dict[str, object] = _read_manifest(store_dir=store)["versions"]["v0.34.0"]["files"]  # type: ignore[index]
        assert set(files) == {"linux-x86_64-appimage", "linux-x86_64-deb"}

    def test_empty_file_exits_2(self, tmp_path: Path) -> None:
        """A zero-byte release file is refused as a usage error."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        (artifacts / LINUX_APPIMAGE_NAME.format(version="0.34.0")).write_bytes(b"")

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 2
        assert not store.exists()

    @pytest.mark.parametrize("version", ["0.34.0", "v0.34", "v0.34.0-", "v01.2.3", "main"])
    def test_malformed_tag_exits_2(self, tmp_path: Path, version: str) -> None:
        """Only a strict SemVer tag with a v prefix is accepted as a desktop version."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", version, "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 2
        assert not store.exists()

    def test_prerelease_is_listed_but_never_becomes_latest(self, tmp_path: Path) -> None:
        """A prerelease publishes as a version entry while latest stays on the release."""
        artifacts_release: Path = tmp_path / "artifacts-release"
        artifacts_pre: Path = tmp_path / "artifacts-pre"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts_release, version="0.34.0", include_mac=False)
        _write_artifacts(artifacts_dir=artifacts_pre, version="0.35.0-rc.1", include_mac=False)
        _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts_release)],
            store_dir=store,
        )

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.35.0-rc.1", "--artifacts-dir", str(artifacts_pre)],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        manifest: dict[str, object] = _read_manifest(store_dir=store)
        assert manifest["latest"] == "v0.34.0"
        assert "v0.35.0-rc.1" in manifest["versions"]  # type: ignore[operator]

    def test_older_patch_is_listed_but_never_becomes_latest(self, tmp_path: Path) -> None:
        """A lower SemVer release does not move latest backwards."""
        artifacts_newer: Path = tmp_path / "artifacts-newer"
        artifacts_older: Path = tmp_path / "artifacts-older"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts_newer, version="0.34.1", include_mac=False)
        _write_artifacts(artifacts_dir=artifacts_older, version="0.34.0", include_mac=False)
        _run_script(
            arguments=["publish", "--version", "v0.34.1", "--artifacts-dir", str(artifacts_newer)],
            store_dir=store,
        )

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts_older)],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        manifest: dict[str, object] = _read_manifest(store_dir=store)
        assert manifest["latest"] == "v0.34.1"
        assert "v0.34.0" in manifest["versions"]  # type: ignore[operator]

    def test_first_prerelease_becomes_latest_only_when_nothing_is_published(self, tmp_path: Path) -> None:
        """With an empty store a prerelease becomes latest, because the manifest has no null latest."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.35.0-rc.1", include_mac=False)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.35.0-rc.1", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        assert _read_manifest(store_dir=store)["latest"] == "v0.35.0-rc.1"

    def test_set_latest_unknown_version_exits_6_and_changes_nothing(self, tmp_path: Path) -> None:
        """set-latest refuses a version that is not in the manifest and leaves it untouched."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )
        snapshot_before: dict[str, bytes] = _snapshot_tree(root=store)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["set-latest", "--version", "v9.9.9"],
            store_dir=store,
        )

        assert result.returncode == 6
        assert result.stderr.startswith("publish-desktop-installer: ")
        assert _snapshot_tree(root=store) == snapshot_before

    def test_dry_run_prints_plan_and_manifest_and_writes_nothing(self, tmp_path: Path) -> None:
        """--dry-run reads and hashes, prints the new manifest, and leaves the store tree unchanged."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        store.mkdir()
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        snapshot_before: dict[str, bytes] = _snapshot_tree(root=store)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts), "--dry-run"],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        assert _snapshot_tree(root=store) == snapshot_before
        assert '"v0.34.0"' in result.stdout
        assert _sha256(path=artifacts / LINUX_APPIMAGE_NAME.format(version="0.34.0")) in result.stdout

    def test_store_mode_and_r2_mode_together_exit_3(self, tmp_path: Path) -> None:
        """Setting SLO_DESKTOP_STORE_DIR alongside R2 credentials is a configuration error."""
        artifacts: Path = tmp_path / "artifacts"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=tmp_path / "store",
            extra_environment={
                "CLOUDFLARE_ACCOUNT_ID": "test-account",
                "CLOUDFLARE_API_TOKEN": "test-token",
            },
        )

        assert result.returncode == 3
        assert "test-token" not in result.stderr
        assert not (tmp_path / "store").exists()

    def test_r2_mode_without_token_exits_3_before_any_upload(self, tmp_path: Path) -> None:
        """R2 mode needs both Cloudflare credentials; the missing token is named, not printed."""
        artifacts: Path = tmp_path / "artifacts"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=None,
            extra_environment={"CLOUDFLARE_ACCOUNT_ID": "test-account"},
        )

        assert result.returncode == 3
        assert result.stderr.startswith("publish-desktop-installer: ")
        assert "CLOUDFLARE_API_TOKEN" in result.stderr

    def test_file_above_300_megabytes_exits_2_before_any_upload(self, tmp_path: Path) -> None:
        """An oversized file is refused by its size before the store is touched.

        A sparse file keeps the test fast and disk-light while reporting the real size.
        """
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        oversized: Path = artifacts / LINUX_APPIMAGE_NAME.format(version="0.34.0")
        with oversized.open("wb") as handle:
            handle.truncate(300 * 1024 * 1024 + 1)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 2
        assert "300" in result.stderr
        assert not store.exists()

    def test_leftover_unlisted_objects_are_overwritten_by_retry(self, tmp_path: Path) -> None:
        """Objects of an unlisted version may be replaced by a retry of the same tag."""
        artifacts: Path = tmp_path / "artifacts"
        store: Path = tmp_path / "store"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        leftover_dir: Path = store / "desktop/v0.34.0"
        leftover_dir.mkdir(parents=True)
        (leftover_dir / LINUX_APPIMAGE_NAME.format(version="0.34.0")).write_bytes(b"stale partial upload")

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )

        assert result.returncode == 0, result.stderr
        appimage_path: Path = artifacts / LINUX_APPIMAGE_NAME.format(version="0.34.0")
        stored: Path = leftover_dir / LINUX_APPIMAGE_NAME.format(version="0.34.0")
        assert stored.read_bytes() == appimage_path.read_bytes()


class TestDeployWorkerAndVerify:
    """Worker config rendering, its configuration exits, and the public check's failure path."""

    def test_dry_run_renders_zone_id_into_a_copy_and_removes_it(self) -> None:
        """deploy-worker --dry-run prints the zone-substituted config and leaves no copy behind."""
        original: str = (WORKER_DIRECTORY / "wrangler.jsonc").read_text()
        assert '"zone_id": "__CLOUDFLARE_ZONE_ID__"' in original

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["deploy-worker", "--dry-run"],
            store_dir=None,
            extra_environment={"CLOUDFLARE_ZONE_ID": TEST_ZONE_ID},
        )

        assert result.returncode == 0, result.stderr
        assert f'"zone_id": "{TEST_ZONE_ID}"' in result.stdout
        assert "__CLOUDFLARE_ZONE_ID__" not in result.stdout
        assert not (WORKER_DIRECTORY / ".wrangler.deploy.jsonc").exists()

    def test_deploy_without_zone_id_exits_3_before_rendering(self) -> None:
        """A real deploy needs the zone id; the missing variable is named and no copy is made."""
        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["deploy-worker"],
            store_dir=None,
            extra_environment={"CLOUDFLARE_ACCOUNT_ID": "test-account", "CLOUDFLARE_API_TOKEN": "test-token"},
        )

        assert result.returncode == 3
        assert "CLOUDFLARE_ZONE_ID" in result.stderr
        assert "test-token" not in result.stderr
        assert not (WORKER_DIRECTORY / ".wrangler.deploy.jsonc").exists()

    def test_zone_id_that_is_not_hex_exits_3(self) -> None:
        """A zone id is written into a config file, so anything but 32 lowercase hex characters is refused."""
        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["deploy-worker", "--dry-run"],
            store_dir=None,
            extra_environment={"CLOUDFLARE_ZONE_ID": "not-a-zone; rm -rf"},
        )

        assert result.returncode == 3
        assert "32-character lowercase hex" in result.stderr

    def test_r2_publish_without_zone_id_exits_3_before_any_upload(self, tmp_path: Path) -> None:
        """R2 remote publish checks the zone id before its first upload, so nothing is sent to R2."""
        artifacts: Path = tmp_path / "artifacts"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=None,
            extra_environment={"CLOUDFLARE_ACCOUNT_ID": "test-account", "CLOUDFLARE_API_TOKEN": "test-token"},
        )

        assert result.returncode == 3
        assert "CLOUDFLARE_ZONE_ID" in result.stderr

    def test_verify_against_unreachable_host_exits_8_and_names_the_url(self) -> None:
        """verify-downloads makes only public HTTP calls; a refused connection is a public-check failure."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port: int = int(probe.getsockname()[1])

        result: subprocess.CompletedProcess[str] = _run_script(
            arguments=["verify-downloads", "--version", "v0.34.0", "--base-url", f"http://127.0.0.1:{port}"],
            store_dir=None,
        )

        assert result.returncode == 8
        assert result.stderr.startswith("publish-desktop-installer: GET http://127.0.0.1:")


def _worker_parser_verdict(*, manifest_path: Path) -> dict[str, str]:
    """Run the Worker's real releaseManifest.ts parser on a manifest file under node.

    Args:
        manifest_path (Path): Manifest text to parse, exactly as stored.

    Returns:
        dict[str, str]: {"kind": "manifest"} when accepted, else {"kind", "reason"} of the rejection.
    """
    completed: subprocess.CompletedProcess[str] = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            PARSER_PROBE,
            WORKER_PARSER_MODULE.as_uri(),
            str(manifest_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    verdict: dict[str, str] = json.loads(completed.stdout.strip().splitlines()[-1])
    return verdict


@pytest.mark.skipif(shutil.which("node") is None, reason="the Worker's manifest parser is checked under node")
class TestManifestAcceptedByWorkerParser:
    """The Worker parser is strict; a manifest the script writes must pass it."""

    def test_manifest_with_mac_and_a_prerelease_is_accepted_by_the_worker_parser(self, tmp_path: Path) -> None:
        """A release with the optional dmg, then a prerelease listed behind it, parses as a valid manifest."""
        store: Path = tmp_path / "store"
        for version, include_mac in (("v0.34.0", True), ("v0.35.0-rc.1", False)):
            artifacts: Path = tmp_path / f"artifacts-{version}"
            _write_artifacts(artifacts_dir=artifacts, version=version.lstrip("v"), include_mac=include_mac)
            result: subprocess.CompletedProcess[str] = _run_script(
                arguments=["publish", "--version", version, "--artifacts-dir", str(artifacts)],
                store_dir=store,
            )
            assert result.returncode == 0, result.stderr

        assert _worker_parser_verdict(manifest_path=store / MANIFEST_KEY) == {"kind": "manifest"}

    def test_worker_parser_rejects_a_manifest_with_an_unknown_key(self, tmp_path: Path) -> None:
        """Control: a tampered manifest is refused, so the acceptance above is a real check."""
        store: Path = tmp_path / "store"
        artifacts: Path = tmp_path / "artifacts"
        _write_artifacts(artifacts_dir=artifacts, version="0.34.0", include_mac=False)
        _run_script(
            arguments=["publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts)],
            store_dir=store,
        )
        tampered: dict[str, object] = _read_manifest(store_dir=store)
        tampered["unexpected"] = True
        (store / MANIFEST_KEY).write_text(json.dumps(tampered))

        assert _worker_parser_verdict(manifest_path=store / MANIFEST_KEY) == {
            "kind": "error",
            "reason": "invalid_schema",
        }


class TestConcurrentPublish:
    """Two real publishers on one store never lose a manifest entry."""

    def test_two_concurrent_publishes_keep_both_versions_or_one_exits_7(self, tmp_path: Path) -> None:
        """Both versions end listed, or the publisher that lost the race exits 7 and writes nothing."""
        store: Path = tmp_path / "store"
        artifacts_one: Path = tmp_path / "artifacts-one"
        artifacts_two: Path = tmp_path / "artifacts-two"
        _write_artifacts(artifacts_dir=artifacts_one, version="0.34.0", include_mac=False)
        _write_artifacts(artifacts_dir=artifacts_two, version="0.34.1", include_mac=False)
        environment: dict[str, str] = dict(os.environ)
        for name in CLOUDFLARE_VARIABLES:
            environment.pop(name, None)
        environment["SLO_DESKTOP_STORE_DIR"] = str(store)
        commands: list[list[str]] = [
            ["bash", str(PUBLISH_SCRIPT), "publish", "--version", "v0.34.0", "--artifacts-dir", str(artifacts_one)],
            ["bash", str(PUBLISH_SCRIPT), "publish", "--version", "v0.34.1", "--artifacts-dir", str(artifacts_two)],
        ]

        processes: list[subprocess.Popen[str]] = [
            subprocess.Popen(
                command,
                cwd=REPOSITORY_ROOT,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for command in commands
        ]
        results: list[tuple[int, str]] = []
        for process in processes:
            _stdout, stderr = process.communicate(timeout=120)
            results.append((process.returncode, stderr))

        listed_versions: set[str] = set(_read_manifest(store_dir=store)["versions"])  # type: ignore[arg-type]
        exit_codes: list[int] = [code for code, _stderr in results]
        if exit_codes == [0, 0]:
            assert listed_versions == {"v0.34.0", "v0.34.1"}
        else:
            assert sorted(exit_codes) == [0, 7]
            assert len(listed_versions) == 1
