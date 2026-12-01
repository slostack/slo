import { describe, expect, it } from 'vitest'
import { detectVisitorPlatform, renderDownloadPage } from '../../downloads-worker/src/downloadPage'
import {
  parseReleaseManifest,
  type ParseReleaseManifestResult,
  type ReleaseManifest
} from '../../downloads-worker/src/releaseManifest'
import { FIXTURE_FILE_FACTS, LATEST_WITHOUT_MAC_TEXT, LATEST_WITH_MAC_TEXT } from './releaseFixtures'

const MAC_UA: string =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36'
const UBUNTU_UA: string = 'Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:127.0) Gecko/20100101 Firefox/127.0'
const IPHONE_UA: string =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1'
const ANDROID_UA: string =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Mobile Safari/537.36'
const WINDOWS_UA: string = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36'

function loadedManifest({ text }: { readonly text: string }): ReleaseManifest {
  const result: ParseReleaseManifestResult = parseReleaseManifest({ text })
  if (result.kind !== 'manifest') {
    throw new Error(`fixture manifest is invalid: ${result.error.message}`)
  }
  return result.manifest
}

const WITH_MAC: ReleaseManifest = loadedManifest({ text: LATEST_WITH_MAC_TEXT })
const WITHOUT_MAC: ReleaseManifest = loadedManifest({ text: LATEST_WITHOUT_MAC_TEXT })

/** The button links of the page, in the order they appear. */
function buttonOrder(html: string): readonly string[] {
  return [...html.matchAll(/href="(\/desktop\/latest\/[^"]+)"/g)].map((match) => match[1])
}

describe('detectVisitorPlatform', () => {
  it.each([
    { name: 'a Mac browser', userAgent: MAC_UA, expected: 'macos' },
    { name: 'an Ubuntu browser', userAgent: UBUNTU_UA, expected: 'linux' },
    { name: 'a Windows browser', userAgent: WINDOWS_UA, expected: 'other' },
    { name: 'an iPhone browser that also says Mac OS X', userAgent: IPHONE_UA, expected: 'other' },
    { name: 'an Android browser that also says Linux', userAgent: ANDROID_UA, expected: 'other' },
    { name: 'a missing User-Agent header', userAgent: null, expected: 'other' },
    { name: 'an empty User-Agent header', userAgent: '', expected: 'other' }
  ])('classifies $name as $expected', ({ userAgent, expected }) => {
    expect(detectVisitorPlatform({ userAgent })).toBe(expected)
  })
})

describe('renderDownloadPage', () => {
  it('shows the latest version, the Slo install hint and a link to releases.json', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'other' })

    expect(html).toContain('v0.34.0')
    expect(html).toContain('curl -fsSL https://get-slo.sh | bash')
    expect(html).toContain('href="/desktop/releases.json"')
  })

  it('shows the macOS button first when the visitor is on macOS', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'macos' })

    expect(buttonOrder(html)[0]).toBe('/desktop/latest/macos')
  })

  it('shows the Linux buttons first when the visitor is on Linux', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'linux' })

    expect(buttonOrder(html).slice(0, 2)).toEqual(['/desktop/latest/linux', '/desktop/latest/deb'])
    expect(buttonOrder(html)).toContain('/desktop/latest/macos')
  })

  it('keeps the macOS button first when the visitor platform is unknown', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'other' })

    expect(buttonOrder(html)).toEqual(['/desktop/latest/macos', '/desktop/latest/linux', '/desktop/latest/deb'])
  })

  it('names Apple silicon on the macOS button and shows the Open Anyway steps under it', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'other' })

    const macosButtonAt: number = html.indexOf('href="/desktop/latest/macos"')
    const openAnywayAt: number = html.indexOf('Open Anyway')
    const linuxButtonAt: number = html.indexOf('href="/desktop/latest/linux"')
    expect(html).toContain('Apple silicon')
    expect(html).toContain('System Settings')
    expect(html).toContain('Privacy &amp; Security')
    expect(macosButtonAt).toBeLessThan(openAnywayAt)
    expect(openAnywayAt).toBeLessThan(linuxButtonAt)
  })

  it('shows the size of each file in megabytes', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'other' })

    expect(html).toContain('201.3 MB')
    expect(html).toContain('118.7 MB')
    expect(html).toContain('120.5 MB')
  })

  it('lists the sha256 of every file of the latest version', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'other' })

    expect(html).toContain('slo-desktop-0.34.0-macos-arm64.dmg')
    expect(html).toContain(FIXTURE_FILE_FACTS.macSha256)
    expect(html).toContain('slo-desktop-0.34.0-linux-x86_64.AppImage')
    expect(html).toContain(FIXTURE_FILE_FACTS.appimageSha256)
    expect(html).toContain('slo-desktop-0.34.0-linux-amd64.deb')
    expect(html).toContain(FIXTURE_FILE_FACTS.debSha256)
  })

  it('says macOS is not available for this version and shows no macOS button when latest has no macOS file', () => {
    const html: string = renderDownloadPage({ manifest: WITHOUT_MAC, visitorPlatform: 'macos' })

    expect(html).toContain('macOS: not available for this version.')
    expect(html).not.toContain('href="/desktop/latest/macos"')
    expect(html).not.toContain('Open Anyway')
    expect(html).toContain('href="/desktop/latest/linux"')
  })

  it('shows the no-release page with the install hint when nothing is published yet', () => {
    const html: string = renderDownloadPage({ manifest: null, visitorPlatform: 'other' })

    expect(html).toContain('No desktop release yet')
    expect(buttonOrder(html)).toEqual([])
    expect(html).toContain('curl -fsSL https://get-slo.sh | bash')
  })

  it('serves a page with no script and with inline CSS only', () => {
    const html: string = renderDownloadPage({ manifest: WITH_MAC, visitorPlatform: 'other' })

    expect(html).not.toMatch(/<script/i)
    expect(html).toContain('<style>')
    expect(html).toContain('#141821')
    expect(html).toContain('#ecedef')
    expect(html).toContain('#ffe36e')
  })

  it('escapes manifest text before it reaches the HTML', () => {
    const hostileFileName: string = '<img src=x onerror="alert(1)">.AppImage'
    const hostile: ReleaseManifest = {
      latest: 'v0.34.0',
      versions: new Map([
        [
          'v0.34.0',
          {
            version: 'v0.34.0',
            publishedAt: '2026-11-30T12:00:00Z',
            commit: '58e73d2',
            files: new Map([
              [
                'linux-x86_64-appimage',
                {
                  objectKey: `desktop/v0.34.0/${hostileFileName}`,
                  fileName: hostileFileName,
                  bytes: 1,
                  sha256: FIXTURE_FILE_FACTS.appimageSha256
                }
              ],
              [
                'linux-x86_64-deb',
                {
                  objectKey: 'desktop/v0.34.0/slo-desktop-0.34.0-linux-amd64.deb',
                  fileName: 'slo-desktop-0.34.0-linux-amd64.deb',
                  bytes: 2,
                  sha256: FIXTURE_FILE_FACTS.debSha256
                }
              ]
            ])
          }
        ]
      ])
    }

    const html: string = renderDownloadPage({ manifest: hostile, visitorPlatform: 'other' })

    expect(html).not.toContain('<img src=x')
    expect(html).toContain('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;.AppImage')
  })
})
