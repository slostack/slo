import type { PlatformKey } from '../../downloads-worker/src/releaseManifest'

/** One file as the fixture manifest describes it. `fileName` is the last segment of the manifest `path`. */
export interface FixtureFile {
  readonly fileName: string
  readonly bytes: number
  readonly sha256: string
}

/** One version of a fixture manifest. A platform key that is absent means the version ships no such file. */
export interface FixtureVersion {
  readonly version: string
  readonly files: Partial<Record<PlatformKey, FixtureFile>>
}

/** One file in the §4.3 wire shape. */
export interface WireFile {
  path: string
  sha256: string
  bytes: number
}

/** One version in the §4.3 wire shape. */
export interface WireVersion {
  published_at: string
  commit: string
  files: Record<string, WireFile>
}

/** The §4.3 manifest in its wire shape (snake_case), before it is stringified. */
export interface WireManifest {
  schema_version: number
  latest: string
  versions: Record<string, WireVersion>
}

const MAC_BYTES: number = 201_345_678
const APPIMAGE_BYTES: number = 118_734_211
const DEB_BYTES: number = 120_512_000

const MAC_SHA256: string = 'a'.repeat(64)
const APPIMAGE_SHA256: string = 'b'.repeat(64)
const DEB_SHA256: string = 'c'.repeat(64)

/** The files one release ships, named per §4.2. macOS is listed only when `includeMac` is true. */
export function filesForVersion({
  version,
  includeMac
}: {
  readonly version: string
  readonly includeMac: boolean
}): Partial<Record<PlatformKey, FixtureFile>> {
  const semver: string = version.slice(1)
  const linuxFiles: Partial<Record<PlatformKey, FixtureFile>> = {
    'linux-x86_64-appimage': {
      fileName: `slo-desktop-${semver}-linux-x86_64.AppImage`,
      bytes: APPIMAGE_BYTES,
      sha256: APPIMAGE_SHA256
    },
    'linux-x86_64-deb': {
      fileName: `slo-desktop-${semver}-linux-amd64.deb`,
      bytes: DEB_BYTES,
      sha256: DEB_SHA256
    }
  }
  if (!includeMac) {
    return linuxFiles
  }
  return {
    'macos-arm64': { fileName: `slo-desktop-${semver}-macos-arm64.dmg`, bytes: MAC_BYTES, sha256: MAC_SHA256 },
    ...linuxFiles
  }
}

/** Builds the §4.3 manifest object. Tests mutate it to make invalid manifests. */
export function buildManifestWire({
  latest,
  versions
}: {
  readonly latest: string
  readonly versions: readonly FixtureVersion[]
}): WireManifest {
  const wireVersions: Record<string, WireVersion> = {}
  for (const fixtureVersion of versions) {
    const wireFiles: Record<string, WireFile> = {}
    for (const [platformKey, file] of Object.entries(fixtureVersion.files)) {
      if (file === undefined) {
        continue
      }
      wireFiles[platformKey] = {
        path: `desktop/${fixtureVersion.version}/${file.fileName}`,
        sha256: file.sha256,
        bytes: file.bytes
      }
    }
    wireVersions[fixtureVersion.version] = {
      published_at: '2026-11-30T12:00:00Z',
      commit: '58e73d2',
      files: wireFiles
    }
  }
  return { schema_version: 1, latest, versions: wireVersions }
}

/** The text of `desktop/releases.json` for the given versions. */
export function buildManifestText({
  latest,
  versions
}: {
  readonly latest: string
  readonly versions: readonly FixtureVersion[]
}): string {
  return JSON.stringify(buildManifestWire({ latest, versions }), null, 2)
}

/** v0.33.0 ships macOS and Linux; v0.34.0 (latest) ships Linux only. */
export const LATEST_WITHOUT_MAC_TEXT: string = buildManifestText({
  latest: 'v0.34.0',
  versions: [
    { version: 'v0.33.0', files: filesForVersion({ version: 'v0.33.0', includeMac: true }) },
    { version: 'v0.34.0', files: filesForVersion({ version: 'v0.34.0', includeMac: false }) }
  ]
})

/**
 * v0.32.0 ships Linux only; v0.34.0 (latest) ships macOS and Linux. A prerelease v0.35.0-rc.1 is listed
 * with macOS and Linux, but latest stays v0.34.0.
 */
export const LATEST_WITH_MAC_TEXT: string = buildManifestText({
  latest: 'v0.34.0',
  versions: [
    { version: 'v0.32.0', files: filesForVersion({ version: 'v0.32.0', includeMac: false }) },
    { version: 'v0.34.0', files: filesForVersion({ version: 'v0.34.0', includeMac: true }) },
    { version: 'v0.35.0-rc.1', files: filesForVersion({ version: 'v0.35.0-rc.1', includeMac: true }) }
  ]
})

/** Expected R2 sizes and hashes of the fixture files, for assertions. */
export const FIXTURE_FILE_FACTS = {
  macBytes: MAC_BYTES,
  appimageBytes: APPIMAGE_BYTES,
  debBytes: DEB_BYTES,
  macSha256: MAC_SHA256,
  appimageSha256: APPIMAGE_SHA256,
  debSha256: DEB_SHA256
} as const
