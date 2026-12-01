import { describe, expect, it } from 'vitest'
import {
  parseReleaseManifest,
  type ParseReleaseManifestResult,
  type ReleaseManifest
} from '../../downloads-worker/src/releaseManifest'
import {
  buildManifestWire,
  filesForVersion,
  FIXTURE_FILE_FACTS,
  LATEST_WITHOUT_MAC_TEXT,
  LATEST_WITH_MAC_TEXT,
  type FixtureVersion,
  type WireManifest
} from './releaseFixtures'

const RELEASE_VERSIONS: readonly FixtureVersion[] = [
  { version: 'v0.34.0', files: filesForVersion({ version: 'v0.34.0', includeMac: true }) }
]

/** Text of a valid v0.34.0 manifest after `mutate` has changed its wire object. */
function mutatedText(mutate: (wire: WireManifest) => void): string {
  const wire: WireManifest = buildManifestWire({ latest: 'v0.34.0', versions: RELEASE_VERSIONS })
  mutate(wire)
  return JSON.stringify(wire)
}

function parsedManifest({ text }: { readonly text: string }): ReleaseManifest {
  const result: ParseReleaseManifestResult = parseReleaseManifest({ text })
  if (result.kind !== 'manifest') {
    throw new Error(`expected a valid manifest, got ${result.error.reason}: ${result.error.message}`)
  }
  return result.manifest
}

function rejectionReason({ text }: { readonly text: string }): string {
  const result: ParseReleaseManifestResult = parseReleaseManifest({ text })
  if (result.kind !== 'error') {
    throw new Error('expected the manifest to be rejected')
  }
  return result.error.reason
}

/** §4.3: the reader accepts exactly the contract shape and reports the reason for anything else. */
describe('parseReleaseManifest for a valid manifest', () => {
  it('reads the latest version and its macOS and Linux files when a release ships all three', () => {
    const manifest: ReleaseManifest = parsedManifest({ text: LATEST_WITH_MAC_TEXT })

    expect(manifest.latest).toBe('v0.34.0')
    const latestVersion = manifest.versions.get('v0.34.0')
    expect(latestVersion?.files.get('macos-arm64')).toEqual({
      objectKey: 'desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg',
      fileName: 'slo-desktop-0.34.0-macos-arm64.dmg',
      bytes: FIXTURE_FILE_FACTS.macBytes,
      sha256: FIXTURE_FILE_FACTS.macSha256
    })
    expect(latestVersion?.files.get('linux-x86_64-deb')?.fileName).toBe('slo-desktop-0.34.0-linux-amd64.deb')
  })

  it('reads a Linux-only release without a macOS file', () => {
    const manifest: ReleaseManifest = parsedManifest({ text: LATEST_WITHOUT_MAC_TEXT })

    const latestVersion = manifest.versions.get('v0.34.0')
    expect(latestVersion?.files.has('macos-arm64')).toBe(false)
    expect(latestVersion?.files.has('linux-x86_64-appimage')).toBe(true)
    expect(latestVersion?.files.has('linux-x86_64-deb')).toBe(true)
  })

  it('keeps a listed prerelease version without making it latest', () => {
    const manifest: ReleaseManifest = parsedManifest({ text: LATEST_WITH_MAC_TEXT })

    expect(manifest.versions.has('v0.35.0-rc.1')).toBe(true)
    expect(manifest.latest).toBe('v0.34.0')
  })

  it('keeps the stored text so /desktop/releases.json can serve it byte for byte', () => {
    const result: ParseReleaseManifestResult = parseReleaseManifest({ text: LATEST_WITH_MAC_TEXT })

    expect(result).toMatchObject({ kind: 'manifest', text: LATEST_WITH_MAC_TEXT })
  })
})

describe('parseReleaseManifest for a rejected manifest', () => {
  it('rejects text that is not JSON when the text does not parse', () => {
    expect(rejectionReason({ text: '{"schema_version": 1,' })).toBe('not_json')
  })

  it('rejects a schema_version above 1 as unsupported when the reader sees version 2', () => {
    const text: string = mutatedText((wire) => {
      wire.schema_version = 2
    })

    expect(rejectionReason({ text })).toBe('unsupported_schema_version')
  })

  it('rejects a manifest without schema_version as invalid when the field is missing', () => {
    const text: string = mutatedText((wire) => {
      delete (wire as Partial<WireManifest>).schema_version
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a latest that names a version the manifest does not list', () => {
    const text: string = mutatedText((wire) => {
      wire.latest = 'v0.99.0'
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a version that has no linux-x86_64-appimage file because both Linux keys are required', () => {
    const text: string = mutatedText((wire) => {
      delete wire.versions['v0.34.0'].files['linux-x86_64-appimage']
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a platform key outside the contract', () => {
    const text: string = mutatedText((wire) => {
      wire.versions['v0.34.0'].files['linux-x86_64-rpm'] = wire.versions['v0.34.0'].files['linux-x86_64-deb']
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a sha256 that is not 64 lowercase hex characters', () => {
    const text: string = mutatedText((wire) => {
      wire.versions['v0.34.0'].files['macos-arm64'].sha256 = 'A'.repeat(64)
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a file of zero bytes because the publisher never writes an empty file', () => {
    const text: string = mutatedText((wire) => {
      wire.versions['v0.34.0'].files['macos-arm64'].bytes = 0
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a file path that does not sit in its own version folder', () => {
    const text: string = mutatedText((wire) => {
      wire.versions['v0.34.0'].files['macos-arm64'].path = 'desktop/v0.33.0/slo-desktop-0.34.0-macos-arm64.dmg'
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a file name with characters that are unsafe in URLs and Content-Disposition', () => {
    const text: string = mutatedText((wire) => {
      wire.versions['v0.34.0'].files['macos-arm64'].path = 'desktop/v0.34.0/evil"; x.dmg'
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a version key without the v prefix or outside SemVer', () => {
    const text: string = mutatedText((wire) => {
      wire.versions['0.34.0'] = wire.versions['v0.34.0']
      delete wire.versions['v0.34.0']
      wire.latest = '0.34.0'
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })

  it('rejects a published_at that is not a UTC timestamp', () => {
    const text: string = mutatedText((wire) => {
      wire.versions['v0.34.0'].published_at = '30 Nov 2026'
    })

    expect(rejectionReason({ text })).toBe('invalid_schema')
  })
})
