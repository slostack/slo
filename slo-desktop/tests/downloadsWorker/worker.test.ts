import { createHash } from 'node:crypto'
import { describe, expect, it, vi, type MockInstance } from 'vitest'
import worker, {
  type DesktopBucket,
  type DesktopBucketObject,
  type DownloadsWorkerEnv
} from '../../downloads-worker/src/index'
import { buildManifestText } from './releaseFixtures'

/**
 * The Worker entry, driven with real Request objects. The bucket is an in-memory stand-in for the R2
 * binding: it holds real bytes and implements only the binding contract. The code under test is the entry.
 */

const MAC_KEY: string = 'desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg'
const APPIMAGE_KEY: string = 'desktop/v0.34.0/slo-desktop-0.34.0-linux-x86_64.AppImage'
const DEB_KEY: string = 'desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb'
const MANIFEST_KEY: string = 'desktop/releases.json'

const MAC_PAYLOAD: Uint8Array = new TextEncoder().encode('slo desktop mac payload, not a real dmg')
const APPIMAGE_PAYLOAD: Uint8Array = new TextEncoder().encode('slo desktop appimage payload')
const DEB_PAYLOAD: Uint8Array = new TextEncoder().encode('slo desktop deb payload')

const MAC_UA: string =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36'

function sha256Hex({ bytes }: { readonly bytes: Uint8Array }): string {
  return createHash('sha256').update(bytes).digest('hex')
}

/** The release manifest of v0.34.0, built from the real bytes above so its sha256 and sizes are true. */
function releaseManifestText({ includeMac }: { readonly includeMac: boolean }): string {
  return buildManifestText({
    latest: 'v0.34.0',
    versions: [
      {
        version: 'v0.34.0',
        files: {
          ...(includeMac
            ? {
                'macos-arm64': {
                  fileName: 'slo-desktop-0.34.0-macos-arm64.dmg',
                  bytes: MAC_PAYLOAD.byteLength,
                  sha256: sha256Hex({ bytes: MAC_PAYLOAD })
                }
              }
            : {}),
          'linux-x86_64-appimage': {
            fileName: 'slo-desktop-0.34.0-linux-x86_64.AppImage',
            bytes: APPIMAGE_PAYLOAD.byteLength,
            sha256: sha256Hex({ bytes: APPIMAGE_PAYLOAD })
          },
          'linux-x86_64-deb': {
            fileName: 'slo-desktop-0.34.0-linux-amd64.deb',
            bytes: DEB_PAYLOAD.byteLength,
            sha256: sha256Hex({ bytes: DEB_PAYLOAD })
          }
        }
      }
    ]
  })
}

/** An in-memory bucket over real bytes, implementing the local binding interface. */
function bucketWith({ objects }: { readonly objects: ReadonlyMap<string, Uint8Array> }): DesktopBucket {
  return {
    async get(key: string): Promise<DesktopBucketObject | null> {
      const bytes: Uint8Array | undefined = objects.get(key)
      if (bytes === undefined) {
        return null
      }
      return {
        body: new Blob([new Uint8Array(bytes)]).stream(),
        text: async (): Promise<string> => new TextDecoder().decode(bytes)
      }
    }
  }
}

function publishedObjects({ includeMac }: { readonly includeMac: boolean }): Map<string, Uint8Array> {
  const objects: Map<string, Uint8Array> = new Map<string, Uint8Array>([
    [MANIFEST_KEY, new TextEncoder().encode(releaseManifestText({ includeMac }))],
    [APPIMAGE_KEY, APPIMAGE_PAYLOAD],
    [DEB_KEY, DEB_PAYLOAD]
  ])
  if (includeMac) {
    objects.set(MAC_KEY, MAC_PAYLOAD)
  }
  return objects
}

function envWith({ objects }: { readonly objects: ReadonlyMap<string, Uint8Array> }): DownloadsWorkerEnv {
  return { DESKTOP_BUCKET: bucketWith({ objects }) }
}

async function fetchFrom({
  env,
  method = 'GET',
  url,
  userAgent
}: {
  readonly env: DownloadsWorkerEnv
  readonly method?: string
  readonly url: string
  readonly userAgent?: string
}): Promise<Response> {
  const headers: Record<string, string> = userAgent === undefined ? {} : { 'user-agent': userAgent }
  return worker.fetch(new Request(url, { method, headers }), env)
}

const BASE_URL: string = 'https://get-slo.sh'

describe('downloads worker: download page', () => {
  it('serves the page as HTML with no-store and the visitor platform button first', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      url: `${BASE_URL}/desktop`,
      userAgent: MAC_UA
    })
    const html: string = await response.text()

    expect(response.status).toBe(200)
    expect(response.headers.get('content-type')).toBe('text/html; charset=utf-8')
    expect(response.headers.get('cache-control')).toBe('no-store')
    expect(html.indexOf('href="/desktop/latest/macos"')).toBeLessThan(html.indexOf('href="/desktop/latest/linux"'))
    expect(html).toContain('v0.34.0')
  })

  it('serves the no-release page with status 200 when no manifest is stored', async () => {
    const response: Response = await fetchFrom({ env: envWith({ objects: new Map() }), url: `${BASE_URL}/desktop/` })

    expect(response.status).toBe(200)
    expect(await response.text()).toContain('No desktop release yet')
  })

  it('serves the page with no body for HEAD and keeps its headers', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      method: 'HEAD',
      url: `${BASE_URL}/desktop`
    })

    expect(response.status).toBe(200)
    expect(response.headers.get('content-type')).toBe('text/html; charset=utf-8')
    expect(await response.text()).toBe('')
  })
})

describe('downloads worker: releases.json', () => {
  it('serves the manifest exactly as stored with application/json and no-store', async () => {
    const storedText: string = releaseManifestText({ includeMac: true })
    const objects: Map<string, Uint8Array> = new Map([[MANIFEST_KEY, new TextEncoder().encode(storedText)]])

    const response: Response = await fetchFrom({ env: envWith({ objects }), url: `${BASE_URL}/desktop/releases.json` })

    expect(response.status).toBe(200)
    expect(response.headers.get('content-type')).toBe('application/json')
    expect(response.headers.get('cache-control')).toBe('no-store')
    expect(await response.text()).toBe(storedText)
  })

  it('answers 404 for releases.json when no manifest is stored', async () => {
    const response: Response = await fetchFrom({ env: envWith({ objects: new Map() }), url: `${BASE_URL}/desktop/releases.json` })

    expect(response.status).toBe(404)
    expect(response.headers.get('content-type')).toBe('text/plain; charset=utf-8')
  })

  it('answers 500 for the page and releases.json when the stored manifest is invalid, and logs the reason', async () => {
    const consoleError: MockInstance = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const objects: Map<string, Uint8Array> = new Map([
      [MANIFEST_KEY, new TextEncoder().encode('{"schema_version": 2, "latest": "v0.34.0", "versions": {}}')]
    ])
    const env: DownloadsWorkerEnv = envWith({ objects })

    try {
      const pageResponse: Response = await fetchFrom({ env, url: `${BASE_URL}/desktop` })
      const manifestResponse: Response = await fetchFrom({ env, url: `${BASE_URL}/desktop/releases.json` })

      expect(pageResponse.status).toBe(500)
      expect(manifestResponse.status).toBe(500)
      expect(await manifestResponse.text()).toContain('manifest')
      expect(consoleError).toHaveBeenCalled()
      expect(String(consoleError.mock.calls[0][0])).toContain('unsupported_schema_version')
    } finally {
      consoleError.mockRestore()
    }
  })
})

describe('downloads worker: latest redirects', () => {
  it('redirects a macOS alias to the versioned file with no-store and no body', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      url: `${BASE_URL}/desktop/latest/macos`
    })

    expect(response.status).toBe(302)
    expect(response.headers.get('location')).toBe('/desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg')
    expect(response.headers.get('cache-control')).toBe('no-store')
    expect(await response.text()).toBe('')
  })

  it('answers 404 naming the version when latest has no macOS file', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: false }) }),
      url: `${BASE_URL}/desktop/latest/macos`
    })

    expect(response.status).toBe(404)
    expect(await response.text()).toContain('v0.34.0')
  })
})

describe('downloads worker: versioned files', () => {
  it('streams the stored bytes with the §4.4 headers', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      url: `${BASE_URL}/desktop/v0.34.0/slo-desktop-0.34.0-macos-arm64.dmg`
    })

    expect(response.status).toBe(200)
    expect(response.headers.get('content-type')).toBe('application/x-apple-diskimage')
    expect(response.headers.get('content-disposition')).toBe(
      'attachment; filename="slo-desktop-0.34.0-macos-arm64.dmg"'
    )
    expect(response.headers.get('content-length')).toBe(String(MAC_PAYLOAD.byteLength))
    expect(response.headers.get('etag')).toBe(`"${sha256Hex({ bytes: MAC_PAYLOAD })}"`)
    expect(response.headers.get('cache-control')).toBe('public, max-age=31536000, immutable')
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(MAC_PAYLOAD)
  })

  it('delivers bytes whose sha256 equals the value in the manifest', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      url: `${BASE_URL}/desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb`
    })
    const body: Uint8Array = new Uint8Array(await response.arrayBuffer())
    const manifestSha256: string = sha256Hex({ bytes: DEB_PAYLOAD })

    expect(sha256Hex({ bytes: body })).toBe(manifestSha256)
    expect(response.headers.get('content-type')).toBe('application/vnd.debian.binary-package')
  })

  it('answers HEAD with the same headers and no body', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      method: 'HEAD',
      url: `${BASE_URL}/desktop/v0.34.0/slo-desktop-0.34.0-linux-x86_64.AppImage`
    })

    expect(response.status).toBe(200)
    expect(response.headers.get('content-length')).toBe(String(APPIMAGE_PAYLOAD.byteLength))
    expect(response.headers.get('content-disposition')).toBe(
      'attachment; filename="slo-desktop-0.34.0-linux-x86_64.AppImage"'
    )
    expect(await response.text()).toBe('')
  })

  it('answers 404 for a file of a version the manifest does not list', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      url: `${BASE_URL}/desktop/v0.33.0/slo-desktop-0.33.0-linux-amd64.deb`
    })

    expect(response.status).toBe(404)
  })

  it('answers 500 and logs the key when a file the manifest lists is missing from the bucket', async () => {
    const consoleError: MockInstance = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const objects: Map<string, Uint8Array> = publishedObjects({ includeMac: true })
    objects.delete(DEB_KEY)

    try {
      const response: Response = await fetchFrom({
        env: envWith({ objects }),
        url: `${BASE_URL}/desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb`
      })

      expect(response.status).toBe(500)
      expect(consoleError).toHaveBeenCalledWith(expect.stringContaining(DEB_KEY))
    } finally {
      consoleError.mockRestore()
    }
  })
})

describe('downloads worker: other requests', () => {
  it('answers 405 with allow GET, HEAD for a POST to the page', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      method: 'POST',
      url: `${BASE_URL}/desktop`
    })

    expect(response.status).toBe(405)
    expect(response.headers.get('allow')).toBe('GET, HEAD')
  })

  it('answers 404 for a path that only shares the /desktop prefix', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: true }) }),
      url: `${BASE_URL}/desktopx`
    })

    expect(response.status).toBe(404)
    expect(response.headers.get('content-type')).toBe('text/plain; charset=utf-8')
  })
})

describe('downloads worker: a manifest without a macOS file', () => {
  it('serves the page with the macOS button absent and the not-available line', async () => {
    const response: Response = await fetchFrom({
      env: envWith({ objects: publishedObjects({ includeMac: false }) }),
      url: `${BASE_URL}/desktop`,
      userAgent: MAC_UA
    })
    const html: string = await response.text()

    expect(response.status).toBe(200)
    expect(html).toContain('macOS: not available for this version.')
    expect(html).not.toContain('href="/desktop/latest/macos"')
  })
})
