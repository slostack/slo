/**
 * Decides what one download request gets (113.a.2.14 §4.4, §9). Pure: no R2, no network, no clock.
 * The Worker entry (`index.ts`) reads the manifest, asks this module for a route, and turns the route into a Response.
 *
 * Decision order: a path outside the routes is 404; a known path with another method is 405; an invalid stored
 * manifest is 500 for every known path; a missing manifest is "nothing published yet"; then the route itself.
 */
import {
  PLATFORM_KEYS,
  type ParseReleaseManifestResult,
  type PlatformKey,
  type ReleaseFile,
  type ReleaseManifest,
  type ReleaseVersion
} from './releaseManifest'

/** What the Worker knows about the stored manifest: nothing stored, or the result of reading it. */
export type ReleaseManifestState = { readonly kind: 'missing' } | ParseReleaseManifestResult

/** A route decision. The Worker maps each kind to one HTTP response; `index.ts` owns the headers and bodies. */
export type DownloadRoute =
  | { readonly kind: 'page'; readonly manifest: ReleaseManifest | null }
  | { readonly kind: 'manifest'; readonly text: string }
  | { readonly kind: 'redirect'; readonly location: string }
  | {
      readonly kind: 'file'
      readonly objectKey: string
      readonly fileName: string
      readonly bytes: number
      readonly sha256: string
      readonly contentType: string
    }
  | { readonly kind: 'notFound'; readonly message: string }
  | { readonly kind: 'methodNotAllowed'; readonly allow: string }
  | { readonly kind: 'manifestInvalid' }

export interface RouteDownloadRequestOptions {
  /** The HTTP method as sent. Only GET and HEAD read; HEAD is answered exactly like GET. */
  readonly method: string
  /** The URL pathname only (no query string). It is compared as sent: percent-encoded bytes never match. */
  readonly path: string
  /** The stored manifest, or `missing` when R2 has no `desktop/releases.json`. */
  readonly manifest: ReleaseManifestState
}

/** A manifest that was read and is valid. */
type PublishedRelease = Extract<ParseReleaseManifestResult, { readonly kind: 'manifest' }>

/** Short names used in `latest` URLs (§4.1). The platform keys are accepted too. */
const PLATFORM_ALIAS_ENTRIES: readonly (readonly [string, PlatformKey])[] = [
  ['macos', 'macos-arm64'],
  ['linux', 'linux-x86_64-appimage'],
  ['deb', 'linux-x86_64-deb'],
  ...PLATFORM_KEYS.map((platformKey: PlatformKey): readonly [string, PlatformKey] => [platformKey, platformKey])
]

/** A Map, not a plain object, so `constructor` or `__proto__` in a URL is an unknown alias. */
const PLATFORM_ALIASES: ReadonlyMap<string, PlatformKey> = new Map<string, PlatformKey>(PLATFORM_ALIAS_ENTRIES)

const READ_METHODS: ReadonlySet<string> = new Set<string>(['GET', 'HEAD'])
const ALLOW_HEADER: string = 'GET, HEAD'

const DOWNLOAD_PREFIX: string = '/desktop/'
const RELEASE_MANIFEST_SEGMENT: string = 'releases.json'
const LATEST_SEGMENT: string = 'latest'

const NOT_FOUND_MESSAGE: string = 'Not found.'
const NO_RELEASE_MESSAGE: string = 'No desktop release is published yet.'
const UNKNOWN_PLATFORM_MESSAGE: string = 'Unknown platform. Use macos, linux, deb, or a platform key.'
const FILE_NOT_PUBLISHED_MESSAGE: string = 'That file is not published.'

/** Content types by extension (§4.4). Anything else is sent as an opaque octet stream. */
const CONTENT_TYPES_BY_EXTENSION: ReadonlyMap<string, string> = new Map<string, string>([
  ['.dmg', 'application/x-apple-diskimage'],
  ['.deb', 'application/vnd.debian.binary-package']
])
const DEFAULT_CONTENT_TYPE: string = 'application/octet-stream'

/** The URL shape after `/desktop`, before any manifest is consulted. */
type DownloadTarget =
  | { readonly kind: 'page' }
  | { readonly kind: 'manifest' }
  | { readonly kind: 'latest'; readonly platformAlias: string }
  | { readonly kind: 'file'; readonly versionKey: string; readonly fileName: string }

/**
 * Routes one download request.
 *
 * @param {RouteDownloadRequestOptions} options - The method, the URL path and the stored manifest state.
 * @returns {DownloadRoute} The decision. Never throws for any input.
 */
export function routeDownloadRequest({ method, path, manifest }: RouteDownloadRequestOptions): DownloadRoute {
  const target: DownloadTarget | null = matchDownloadTarget({ path })
  if (target === null) {
    return { kind: 'notFound', message: NOT_FOUND_MESSAGE }
  }
  if (!READ_METHODS.has(method)) {
    return { kind: 'methodNotAllowed', allow: ALLOW_HEADER }
  }
  if (manifest.kind === 'error') {
    return { kind: 'manifestInvalid' }
  }
  const release: PublishedRelease | null = manifest.kind === 'manifest' ? manifest : null
  return routeTarget({ target, release })
}

/**
 * Recognises the §4.4 URL shapes. Returns null for anything else, including `/desktopx` and deep paths.
 */
function matchDownloadTarget({ path }: { readonly path: string }): DownloadTarget | null {
  if (path === '/desktop' || path === '/desktop/') {
    return { kind: 'page' }
  }
  if (!path.startsWith(DOWNLOAD_PREFIX)) {
    return null
  }
  const segments: string[] = path.slice(DOWNLOAD_PREFIX.length).split('/')
  if (segments.length === 1 && segments[0] === RELEASE_MANIFEST_SEGMENT) {
    return { kind: 'manifest' }
  }
  if (segments.length !== 2) {
    return null
  }
  const [firstSegment, secondSegment] = segments
  if (firstSegment === LATEST_SEGMENT) {
    return { kind: 'latest', platformAlias: secondSegment }
  }
  return { kind: 'file', versionKey: firstSegment, fileName: secondSegment }
}

function routeTarget({
  target,
  release
}: {
  readonly target: DownloadTarget
  readonly release: PublishedRelease | null
}): DownloadRoute {
  switch (target.kind) {
    case 'page':
      return { kind: 'page', manifest: release === null ? null : release.manifest }
    case 'manifest':
      if (release === null) {
        return { kind: 'notFound', message: NO_RELEASE_MESSAGE }
      }
      return { kind: 'manifest', text: release.text }
    case 'latest':
      return routeLatest({ platformAlias: target.platformAlias, release })
    case 'file':
      return routeFile({ versionKey: target.versionKey, fileName: target.fileName, release })
    default: {
      const unhandled: never = target
      throw new Error(`unhandled download target: ${JSON.stringify(unhandled)}`)
    }
  }
}

/** `latest/<alias>` redirects to the latest version's file. 404 names the version when that file is missing. */
function routeLatest({
  platformAlias,
  release
}: {
  readonly platformAlias: string
  readonly release: PublishedRelease | null
}): DownloadRoute {
  if (release === null) {
    return { kind: 'notFound', message: NO_RELEASE_MESSAGE }
  }
  const platformKey: PlatformKey | undefined = PLATFORM_ALIASES.get(platformAlias)
  if (platformKey === undefined) {
    return { kind: 'notFound', message: UNKNOWN_PLATFORM_MESSAGE }
  }
  const latestVersion: string = release.manifest.latest
  const latestFile: ReleaseFile | undefined = release.manifest.versions.get(latestVersion)?.files.get(platformKey)
  if (latestFile === undefined) {
    return { kind: 'notFound', message: `Slo Desktop ${latestVersion} has no ${platformKey} file.` }
  }
  return { kind: 'redirect', location: `${DOWNLOAD_PREFIX}${latestVersion}/${latestFile.fileName}` }
}

/** `vX.Y.Z/<file name>` streams only a file that the listed version names. Anything else is 404. */
function routeFile({
  versionKey,
  fileName,
  release
}: {
  readonly versionKey: string
  readonly fileName: string
  readonly release: PublishedRelease | null
}): DownloadRoute {
  if (release === null) {
    return { kind: 'notFound', message: NO_RELEASE_MESSAGE }
  }
  const version: ReleaseVersion | undefined = release.manifest.versions.get(versionKey)
  const file: ReleaseFile | undefined = version === undefined ? undefined : findFileNamed({ version, fileName })
  if (file === undefined) {
    return { kind: 'notFound', message: FILE_NOT_PUBLISHED_MESSAGE }
  }
  return {
    kind: 'file',
    objectKey: file.objectKey,
    fileName: file.fileName,
    bytes: file.bytes,
    sha256: file.sha256,
    contentType: contentTypeFor({ fileName: file.fileName })
  }
}

function findFileNamed({
  version,
  fileName
}: {
  readonly version: ReleaseVersion
  readonly fileName: string
}): ReleaseFile | undefined {
  return [...version.files.values()].find((file: ReleaseFile): boolean => file.fileName === fileName)
}

function contentTypeFor({ fileName }: { readonly fileName: string }): string {
  const dotAt: number = fileName.lastIndexOf('.')
  if (dotAt === -1) {
    return DEFAULT_CONTENT_TYPE
  }
  return CONTENT_TYPES_BY_EXTENSION.get(fileName.slice(dotAt).toLowerCase()) ?? DEFAULT_CONTENT_TYPE
}
