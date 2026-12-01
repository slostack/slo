import { describe, expect, it } from 'vitest'
import {
  routeDownloadRequest,
  type DownloadRoute,
  type ReleaseManifestState
} from '../../downloads-worker/src/downloadRoutes'
import {
  parseReleaseManifest,
  type ParseReleaseManifestResult
} from '../../downloads-worker/src/releaseManifest'
import {
  FIXTURE_FILE_FACTS,
  LATEST_WITHOUT_MAC_TEXT,
  LATEST_WITH_MAC_TEXT
} from './releaseFixtures'

type LoadedManifest = Extract<ParseReleaseManifestResult, { readonly kind: 'manifest' }>

/** A parsed manifest for `text`. Fails the test when the fixture itself is invalid. */
function loadedManifest({ text }: { readonly text: string }): LoadedManifest {
  const result: ParseReleaseManifestResult = parseReleaseManifest({ text })
  if (result.kind !== 'manifest') {
    throw new Error(`fixture manifest is invalid: ${result.error.message}`)
  }
  return result
}

const MISSING: ReleaseManifestState = { kind: 'missing' }
const INVALID: ReleaseManifestState = parseReleaseManifest({ text: '{"schema_version": 2}' })
const WITH_MAC: LoadedManifest = loadedManifest({ text: LATEST_WITH_MAC_TEXT })
const WITHOUT_MAC: LoadedManifest = loadedManifest({ text: LATEST_WITHOUT_MAC_TEXT })

const MAC_V034_PATH: string = '/desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg'

function routeGet({ path, manifest }: { readonly path: string; readonly manifest: ReleaseManifestState }): DownloadRoute {
  return routeDownloadRequest({ method: 'GET', path, manifest })
}

describe('routeDownloadRequest for the download page (§4.4 row 1)', () => {
  it.each([{ path: '/desktop' }, { path: '/desktop/' }])(
    'routes $path to the page with the manifest when a release is published',
    ({ path }) => {
      expect(routeGet({ path, manifest: WITH_MAC })).toEqual({ kind: 'page', manifest: WITH_MAC.manifest })
    }
  )

  it('routes HEAD on the page the same way as GET', () => {
    expect(routeDownloadRequest({ method: 'HEAD', path: '/desktop', manifest: WITH_MAC })).toEqual({
      kind: 'page',
      manifest: WITH_MAC.manifest
    })
  })

  it('routes the page with a null manifest when nothing is published yet', () => {
    expect(routeGet({ path: '/desktop', manifest: MISSING })).toEqual({ kind: 'page', manifest: null })
  })

  it('answers the page with manifestInvalid when the stored manifest is invalid', () => {
    expect(routeGet({ path: '/desktop/', manifest: INVALID })).toEqual({ kind: 'manifestInvalid' })
  })
})

describe('routeDownloadRequest for releases.json (§4.4 row 2)', () => {
  it('routes releases.json to the manifest when one is published', () => {
    expect(routeGet({ path: '/desktop/releases.json', manifest: WITH_MAC })).toEqual({
      kind: 'manifest',
      text: LATEST_WITH_MAC_TEXT
    })
  })

  it('answers 404 for releases.json when nothing is published yet', () => {
    expect(routeGet({ path: '/desktop/releases.json', manifest: MISSING })).toMatchObject({ kind: 'notFound' })
  })

  it('answers manifestInvalid for releases.json when the stored manifest is invalid', () => {
    expect(routeGet({ path: '/desktop/releases.json', manifest: INVALID })).toEqual({ kind: 'manifestInvalid' })
  })
})

describe('routeDownloadRequest for latest aliases (§4.4 row 3)', () => {
  it.each([
    {
      alias: 'macos',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg'
    },
    {
      alias: 'macos-arm64',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg'
    },
    {
      alias: 'linux',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-x86_64.AppImage'
    },
    {
      alias: 'linux-x86_64-appimage',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-x86_64.AppImage'
    },
    {
      alias: 'deb',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb'
    },
    {
      alias: 'linux-x86_64-deb',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb'
    }
  ])('redirects the $alias alias to the latest file at $location', ({ alias, location }) => {
    expect(routeGet({ path: `/desktop/latest/${alias}`, manifest: WITH_MAC })).toEqual({
      kind: 'redirect',
      location
    })
  })

  it('answers the latest alias with a redirect for HEAD as for GET', () => {
    expect(routeDownloadRequest({ method: 'HEAD', path: '/desktop/latest/deb', manifest: WITH_MAC })).toEqual({
      kind: 'redirect',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb'
    })
  })

  it('answers 404 that names the latest version when latest has no macOS file', () => {
    const route: DownloadRoute = routeGet({ path: '/desktop/latest/macos', manifest: WITHOUT_MAC })

    expect(route).toMatchObject({ kind: 'notFound' })
    expect(route).toHaveProperty('message', expect.stringContaining('v0.34.0'))
  })

  it('redirects a Linux alias when latest has the Linux file even though it has no macOS file', () => {
    expect(routeGet({ path: '/desktop/latest/linux', manifest: WITHOUT_MAC })).toEqual({
      kind: 'redirect',
      location: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-x86_64.AppImage'
    })
  })

  it.each([
    { path: '/desktop/latest/bogus' },
    { path: '/desktop/latest/' },
    { path: '/desktop/latest/constructor' },
    { path: '/desktop/latest/__proto__' }
  ])('answers 404 for the unknown alias at $path', ({ path }) => {
    expect(routeGet({ path, manifest: WITH_MAC })).toMatchObject({ kind: 'notFound' })
  })

  it('answers 404 for a latest alias when nothing is published yet', () => {
    expect(routeGet({ path: '/desktop/latest/linux', manifest: MISSING })).toMatchObject({ kind: 'notFound' })
  })

  it('answers manifestInvalid for a latest alias when the stored manifest is invalid', () => {
    expect(routeGet({ path: '/desktop/latest/linux', manifest: INVALID })).toEqual({ kind: 'manifestInvalid' })
  })
})

describe('routeDownloadRequest for versioned files (§4.4 row 4)', () => {
  it('streams a file of a listed version when the file name is one of its files', () => {
    expect(routeGet({ path: '/desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg', manifest: WITH_MAC })).toEqual({
      kind: 'file',
      objectKey: 'desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg',
      fileName: 'slo-desktop-0.34.0-macos-arm64.dmg',
      bytes: FIXTURE_FILE_FACTS.macBytes,
      sha256: FIXTURE_FILE_FACTS.macSha256,
      contentType: 'application/x-apple-diskimage'
    })
  })

  it('routes HEAD on a file the same way as GET', () => {
    expect(
      routeDownloadRequest({ method: 'HEAD', path: MAC_V034_PATH, manifest: WITH_MAC })
    ).toMatchObject({ kind: 'file', fileName: 'slo-desktop-0.34.0-macos-arm64.dmg' })
  })

  it('streams a file of an older listed version that still lists that file', () => {
    expect(
      routeGet({ path: '/desktop/v0.33.0/slo-desktop-0.33.0-macos-arm64.dmg', manifest: WITHOUT_MAC })
    ).toMatchObject({ kind: 'file', objectKey: 'desktop/v0.33.0/slo-desktop-0.33.0-macos-arm64.dmg' })
  })

  it('answers 404 for a macOS file of a version that does not list one', () => {
    expect(routeGet({ path: '/desktop/v0.33.0/slo-desktop-0.33.0-macos-arm64.dmg', manifest: WITH_MAC })).toMatchObject(
      { kind: 'notFound' }
    )
  })

  it('answers 404 for a file name the version does not list, even when the version is published', () => {
    expect(
      routeGet({ path: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-x86_64.rpm', manifest: WITH_MAC })
    ).toMatchObject({ kind: 'notFound' })
  })

  it('answers 404 for a version that is not in the manifest', () => {
    expect(routeGet({ path: '/desktop/v0.99.0/slo-desktop-0.99.0-macos-arm64.dmg', manifest: WITH_MAC })).toMatchObject(
      { kind: 'notFound' }
    )
  })

  it('streams a listed prerelease file without making it latest', () => {
    expect(
      routeGet({ path: '/desktop/v0.35.0-rc.1/slo-desktop-0.35.0-rc.1-linux-x86_64.AppImage', manifest: WITH_MAC })
    ).toMatchObject({ kind: 'file', contentType: 'application/octet-stream' })
  })

  it.each([
    { path: '/desktop/v0.34.0' },
    { path: '/desktop/v0.34.0/' },
    { path: '/desktop/v0.34.0/does-not-exist.deb' },
    { path: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64%2Edeb' }
  ])('answers 404 for the malformed or unknown file path $path', ({ path }) => {
    expect(routeGet({ path, manifest: WITH_MAC })).toMatchObject({ kind: 'notFound' })
  })

  it.each([
    {
      fileName: 'slo-desktop-0.34.0-macos-arm64.dmg',
      contentType: 'application/x-apple-diskimage'
    },
    {
      fileName: 'slo-desktop-0.34.0-linux-amd64.deb',
      contentType: 'application/vnd.debian.binary-package'
    },
    {
      fileName: 'slo-desktop-0.34.0-linux-x86_64.AppImage',
      contentType: 'application/octet-stream'
    }
  ])('serves $fileName as $contentType', ({ fileName, contentType }) => {
    expect(routeGet({ path: `/desktop/v0.34.0/${fileName}`, manifest: WITH_MAC })).toMatchObject({
      kind: 'file',
      contentType
    })
  })

  it('answers 404 for a file when nothing is published yet', () => {
    expect(routeGet({ path: MAC_V034_PATH, manifest: MISSING })).toMatchObject({ kind: 'notFound' })
  })

  it('answers manifestInvalid for a file when the stored manifest is invalid', () => {
    expect(routeGet({ path: MAC_V034_PATH, manifest: INVALID })).toEqual({ kind: 'manifestInvalid' })
  })
})

describe('routeDownloadRequest for paths outside the routes (§4.4 row 5)', () => {
  it.each([
    { path: '/desktopx' },
    { path: '/desktop.json' },
    { path: '/desktop/a/b/c' },
    { path: '/desktop/latest/linux/extra' },
    { path: '/desktop/releases.json/' },
    { path: '/desktop//' },
    { path: '/' }
  ])('answers 404 for $path', ({ path }) => {
    expect(routeGet({ path, manifest: WITH_MAC })).toMatchObject({ kind: 'notFound' })
  })

  it('answers 404 for an unmatched path even when the stored manifest is invalid', () => {
    expect(routeGet({ path: '/desktopx', manifest: INVALID })).toMatchObject({ kind: 'notFound' })
  })
})

describe('routeDownloadRequest for other methods (§4.4 row 6)', () => {
  it.each([
    { method: 'POST', path: '/desktop' },
    { method: 'PUT', path: '/desktop/releases.json' },
    { method: 'DELETE', path: '/desktop/latest/linux' },
    { method: 'POST', path: '/desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb' }
  ])('answers 405 with allow GET, HEAD for $method $path', ({ method, path }) => {
    expect(routeDownloadRequest({ method, path, manifest: WITH_MAC })).toEqual({
      kind: 'methodNotAllowed',
      allow: 'GET, HEAD'
    })
  })

  it('answers 405 before it reads the manifest, so an invalid manifest does not change the answer', () => {
    expect(routeDownloadRequest({ method: 'POST', path: '/desktop', manifest: INVALID })).toEqual({
      kind: 'methodNotAllowed',
      allow: 'GET, HEAD'
    })
  })

  it('answers 404 rather than 405 for a method on a path outside the routes', () => {
    expect(routeDownloadRequest({ method: 'POST', path: '/desktopx', manifest: WITH_MAC })).toMatchObject({
      kind: 'notFound'
    })
  })
})
