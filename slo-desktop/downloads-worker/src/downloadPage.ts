/**
 * The download page at `/desktop` (113.a.2.14 §4.4): the latest version, one button per file with the visitor's
 * platform first, file sizes, the sha256 of every file, the Slo install hint and a link to `releases.json`.
 *
 * Pure: no I/O and no scripts. Every value from the manifest passes through `escapeHtml`.
 */
import { PLATFORM_KEYS, type ReleaseFile, type ReleaseManifest, type ReleaseVersion } from './releaseManifest'

/** The platform a visitor's browser reports. `other` covers iOS, Android, Windows and unknown agents. */
export type VisitorPlatform = 'macos' | 'linux' | 'other'

/** Options for {@link renderDownloadPage}. */
export interface RenderDownloadPageOptions {
  /** The valid manifest, or null when nothing is published yet. */
  readonly manifest: ReleaseManifest | null
  /** The platform whose section is shown first. */
  readonly visitorPlatform: VisitorPlatform
}

/** iOS and Android user agents also contain "Mac OS X" or "Linux", so they are checked first. */
const MOBILE_AGENT_PATTERN: RegExp = /iPhone|iPad|iPod|Android/
const MAC_AGENT_PATTERN: RegExp = /Macintosh|Mac OS X/
const LINUX_AGENT_PATTERN: RegExp = /Linux/

const HTML_ESCAPES: Readonly<Record<string, string>> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;'
}

const INSTALL_COMMAND: string = 'curl -fsSL https://get-slo.sh | bash'

/**
 * Names the platform a User-Agent comes from, for choosing which section to show first.
 *
 * @param {{ userAgent: string | null }} options - The User-Agent header, or null when the request has none.
 * @returns {VisitorPlatform} `macos` or `linux` for desktop browsers, `other` for everything else.
 */
export function detectVisitorPlatform({ userAgent }: { readonly userAgent: string | null }): VisitorPlatform {
  if (userAgent === null || MOBILE_AGENT_PATTERN.test(userAgent)) {
    return 'other'
  }
  if (MAC_AGENT_PATTERN.test(userAgent)) {
    return 'macos'
  }
  if (LINUX_AGENT_PATTERN.test(userAgent)) {
    return 'linux'
  }
  return 'other'
}

/**
 * Renders the whole download page as one HTML document with inline CSS and no scripts.
 *
 * @param {RenderDownloadPageOptions} options - The manifest (or null for the no-release page) and the visitor platform.
 * @returns {string} The HTML document. Every manifest value in it is escaped.
 * @throws {Error} When the manifest's latest version is not in its own `versions`. The reader never produces that.
 */
export function renderDownloadPage({ manifest, visitorPlatform }: RenderDownloadPageOptions): string {
  if (manifest === null) {
    const noReleaseBodyHtml: string = [
      renderHeader({ versionLabel: null }),
      renderNoReleaseBody(),
      renderInstallHint(),
      renderFooter()
    ].join('\n')
    return renderDocument({ bodyHtml: noReleaseBodyHtml })
  }
  const latestVersion: ReleaseVersion | undefined = manifest.versions.get(manifest.latest)
  if (latestVersion === undefined) {
    throw new Error(`release manifest latest ${manifest.latest} is not listed`)
  }
  return renderDocument({ bodyHtml: renderReleaseBody({ version: latestVersion, visitorPlatform }) })
}

function renderReleaseBody({
  version,
  visitorPlatform
}: {
  readonly version: ReleaseVersion
  readonly visitorPlatform: VisitorPlatform
}): string {
  const macosSection: string = renderMacosSection({ file: version.files.get('macos-arm64') })
  const linuxSection: string = renderLinuxSection({
    appImage: version.files.get('linux-x86_64-appimage'),
    deb: version.files.get('linux-x86_64-deb')
  })
  const platformSections: readonly string[] =
    visitorPlatform === 'linux' ? [linuxSection, macosSection] : [macosSection, linuxSection]
  return [
    renderHeader({ versionLabel: version.version }),
    ...platformSections,
    renderChecksums({ version }),
    renderInstallHint(),
    renderFooter()
  ].join('\n')
}

function renderNoReleaseBody(): string {
  return '<section class="notice"><p>No desktop release yet.</p></section>'
}

function renderHeader({ versionLabel }: { readonly versionLabel: string | null }): string {
  const versionHtml: string =
    versionLabel === null ? '' : `\n  <p class="version">${escapeHtml({ text: versionLabel })}</p>`
  return `<header>\n  <h1>Slo Desktop</h1>${versionHtml}\n</header>`
}

/** The macOS section. Without a macOS file the line says so and no button or Open Anyway note is shown. */
function renderMacosSection({ file }: { readonly file: ReleaseFile | undefined }): string {
  if (file === undefined) {
    return [
      '<section class="platform" id="macos">',
      '  <h2>macOS</h2>',
      '  <p class="unavailable">macOS: not available for this version.</p>',
      '</section>'
    ].join('\n')
  }
  return [
    '<section class="platform" id="macos">',
    '  <h2>macOS</h2>',
    '  <a class="button" href="/desktop/latest/macos">Download for macOS</a>',
    `  <p class="meta">Apple silicon (M1 or later) · ${formatMegabytes({ bytes: file.bytes })}</p>`,
    '  <div class="note">',
    '    <p>This build is not signed yet. Open it once:</p>',
    '    <ol>',
    '      <li>Try to open Slo Desktop. macOS blocks it the first time.</li>',
    '      <li>Open System Settings → Privacy &amp; Security.</li>',
    '      <li>Click &quot;Open Anyway&quot; next to Slo Desktop, then confirm.</li>',
    '    </ol>',
    '  </div>',
    '</section>'
  ].join('\n')
}

function renderLinuxSection({
  appImage,
  deb
}: {
  readonly appImage: ReleaseFile | undefined
  readonly deb: ReleaseFile | undefined
}): string {
  const appImageHtml: string =
    appImage === undefined
      ? ''
      : [
          '  <a class="button" href="/desktop/latest/linux">Download AppImage</a>',
          `  <p class="meta">Linux x86_64 · ${formatMegabytes({ bytes: appImage.bytes })} · needs libfuse2</p>`
        ].join('\n')
  const debHtml: string =
    deb === undefined
      ? ''
      : [
          '  <a class="button secondary" href="/desktop/latest/deb">Download .deb</a>',
          `  <p class="meta">Ubuntu, Debian · x86_64 · ${formatMegabytes({ bytes: deb.bytes })}</p>`
        ].join('\n')
  return [
    '<section class="platform" id="linux">',
    '  <h2>Linux (x86_64)</h2>',
    appImageHtml,
    debHtml,
    '  <p class="note">On Ubuntu, use the .deb. The AppImage needs libfuse2.</p>',
    '</section>'
  ]
    .filter((line: string): boolean => line !== '')
    .join('\n')
}

function renderChecksums({ version }: { readonly version: ReleaseVersion }): string {
  const entries: string[] = []
  for (const platformKey of PLATFORM_KEYS) {
    const file: ReleaseFile | undefined = version.files.get(platformKey)
    if (file === undefined) {
      continue
    }
    entries.push(
      `  <dt>${escapeHtml({ text: file.fileName })}</dt>`,
      `  <dd><code>${escapeHtml({ text: file.sha256 })}</code></dd>`
    )
  }
  return ['<section class="checksums">', '  <h2>SHA-256</h2>', '  <dl>', ...entries, '  </dl>', '</section>'].join('\n')
}

function renderInstallHint(): string {
  return [
    '<section class="install">',
    '  <h2>Install Slo</h2>',
    '  <p>Slo Desktop needs Slo, the command-line tool. Install it first:</p>',
    `  <pre><code>${escapeHtml({ text: INSTALL_COMMAND })}</code></pre>`,
    '</section>'
  ].join('\n')
}

function renderFooter(): string {
  return '<footer><p><a href="/desktop/releases.json">Release manifest (releases.json)</a></p></footer>'
}

function renderDocument({ bodyHtml }: { readonly bodyHtml: string }): string {
  return [
    '<!doctype html>',
    '<html lang="en">',
    '<head>',
    '<meta charset="utf-8">',
    '<meta name="viewport" content="width=device-width, initial-scale=1">',
    '<title>Slo Desktop downloads</title>',
    `<style>${PAGE_CSS}</style>`,
    '</head>',
    '<body>',
    `<main>\n${bodyHtml}\n</main>`,
    '</body>',
    '</html>'
  ].join('\n')
}

/** Site palette: dark paper #141821, ink #ecedef, gold #ffe36e. Inline, so the page needs no second request. */
const PAGE_CSS: string = `
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: #141821; color: #ecedef; font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 40rem; margin: 0 auto; padding: 2rem 16px; }
h1 { font-size: 2rem; margin: 0; }
h2 { font-size: 1.125rem; margin: 2rem 0 0.5rem; }
.version { color: #ffe36e; font-weight: 600; margin: 0.25rem 0 0; }
.platform { border-top: 1px solid rgba(236, 237, 239, 0.15); padding-top: 0.5rem; margin-top: 1.5rem; }
.button { display: inline-block; background: #ffe36e; color: #141821; font-weight: 600; padding: 0.7rem 1.2rem; border-radius: 8px; text-decoration: none; margin: 0.25rem 0; }
.button.secondary { background: transparent; color: #ffe36e; border: 1px solid #ffe36e; }
.meta { margin: 0.25rem 0 0.75rem; opacity: 0.8; font-size: 0.9rem; }
.note { font-size: 0.9rem; background: rgba(255, 227, 110, 0.08); border-left: 3px solid #ffe36e; padding: 0.5rem 0.75rem; }
.note p { margin: 0.25rem 0; }
.note ol { margin: 0.25rem 0; padding-left: 1.25rem; }
.unavailable { opacity: 0.8; margin: 0.25rem 0; }
dt { font-size: 0.9rem; margin-top: 0.75rem; word-break: break-all; }
dd { margin: 0.15rem 0 0; }
code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.85rem; word-break: break-all; }
pre { background: rgba(236, 237, 239, 0.06); padding: 0.75rem; border-radius: 8px; overflow-x: auto; white-space: pre-wrap; }
a { color: #ffe36e; }
footer { margin-top: 2rem; font-size: 0.9rem; }
`

function formatMegabytes({ bytes }: { readonly bytes: number }): string {
  return `${(bytes / 1_000_000).toFixed(1)} MB`
}

function escapeHtml({ text }: { readonly text: string }): string {
  return text.replace(/[&<>"']/g, (character: string): string => HTML_ESCAPES[character])
}
