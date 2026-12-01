/**
 * The release manifest (`desktop/releases.json`): the one record of which Slo Desktop versions are published
 * and which one is latest (113.a.2.14 §4.3).
 *
 * This module owns the wire shape (snake_case, as the publish script writes it). Every other module reads the
 * camelCase `ReleaseManifest` returned here. A manifest is either fully valid or rejected with a reason; the
 * Worker never serves a partly understood manifest.
 */
import { z } from 'zod'

/** The only manifest schema this reader understands. A higher number is rejected rather than guessed at. */
export const SUPPORTED_SCHEMA_VERSION: number = 1

/** Platform keys of the packaged files (§4.1). A release always has both Linux keys; macOS is optional. */
export const PLATFORM_KEYS = ['macos-arm64', 'linux-x86_64-appimage', 'linux-x86_64-deb'] as const

export type PlatformKey = (typeof PLATFORM_KEYS)[number]

/** One published file. `objectKey` is the R2 key, `fileName` the last segment of it. */
export interface ReleaseFile {
  readonly objectKey: string
  readonly fileName: string
  readonly bytes: number
  readonly sha256: string
}

/** One published version. `version` keeps the `v` prefix, like the git tag. */
export interface ReleaseVersion {
  readonly version: string
  readonly publishedAt: string
  readonly commit: string
  readonly files: ReadonlyMap<PlatformKey, ReleaseFile>
}

/** A valid manifest. `latest` names a version in `versions`. */
export interface ReleaseManifest {
  readonly latest: string
  readonly versions: ReadonlyMap<string, ReleaseVersion>
}

/** Why a manifest was rejected. The Worker logs it and answers 500. */
export type ManifestErrorReason = 'not_json' | 'unsupported_schema_version' | 'invalid_schema'

export interface ManifestError {
  readonly reason: ManifestErrorReason
  readonly message: string
}

/** A valid manifest keeps the text it was read from, so `/desktop/releases.json` can serve it as stored. */
export type ParseReleaseManifestResult =
  | { readonly kind: 'manifest'; readonly manifest: ReleaseManifest; readonly text: string }
  | { readonly kind: 'error'; readonly error: ManifestError }

/** Tags are SemVer with a `v` prefix. Prerelease and build suffixes are allowed; they are listed, not latest. */
const VERSION_PATTERN: RegExp =
  /^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?(\+[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$/

const SHA256_PATTERN: RegExp = /^[0-9a-f]{64}$/

/**
 * A file name that is safe in a URL path and in a Content-Disposition header. It starts with a letter or
 * digit, so `.` and `..` are excluded.
 */
const FILE_NAME_PATTERN: RegExp = /^[A-Za-z0-9][A-Za-z0-9._+-]*$/

const WireFileSchema = z
  .object({
    path: z.string(),
    sha256: z.string().regex(SHA256_PATTERN),
    bytes: z.number().int().positive()
  })
  .strict()

const WireVersionSchema = z
  .object({
    published_at: z.string().datetime(),
    commit: z.string().min(1),
    files: z
      .object({
        'macos-arm64': WireFileSchema.optional(),
        'linux-x86_64-appimage': WireFileSchema,
        'linux-x86_64-deb': WireFileSchema
      })
      .strict()
  })
  .strict()

const WireManifestSchema = z
  .object({
    schema_version: z.literal(SUPPORTED_SCHEMA_VERSION),
    latest: z.string().regex(VERSION_PATTERN),
    versions: z.record(z.string().regex(VERSION_PATTERN), WireVersionSchema)
  })
  .strict()

const SchemaVersionProbeSchema = z.object({ schema_version: z.number() })

type WireManifest = z.infer<typeof WireManifestSchema>
type WireVersion = z.infer<typeof WireVersionSchema>
type WireFile = z.infer<typeof WireFileSchema>

/**
 * Reads the text of `desktop/releases.json`. Returns the manifest, or the reason it must not be served.
 *
 * @param {{ text: string }} options - The stored manifest text, exactly as read from R2.
 * @returns {ParseReleaseManifestResult} `kind: 'manifest'` with the parsed manifest and the same text, or
 * `kind: 'error'` with `not_json`, `unsupported_schema_version` (a schema number above 1) or `invalid_schema`.
 */
export function parseReleaseManifest({ text }: { readonly text: string }): ParseReleaseManifestResult {
  const json: { readonly ok: true; readonly value: unknown } | { readonly ok: false } = readJson({ text })
  if (!json.ok) {
    return manifestError({ reason: 'not_json', message: 'The release manifest is not valid JSON.' })
  }

  const schemaProbe = SchemaVersionProbeSchema.safeParse(json.value)
  if (schemaProbe.success && schemaProbe.data.schema_version !== SUPPORTED_SCHEMA_VERSION) {
    const found: number = schemaProbe.data.schema_version
    return manifestError({
      reason: 'unsupported_schema_version',
      message: `Release manifest schema_version ${found} is not supported; this reader understands ${SUPPORTED_SCHEMA_VERSION}.`
    })
  }

  const wire = WireManifestSchema.safeParse(json.value)
  if (!wire.success) {
    return manifestError({ reason: 'invalid_schema', message: describeZodIssues({ error: wire.error }) })
  }

  const problem: string | null = findCrossFieldProblem({ wire: wire.data })
  if (problem !== null) {
    return manifestError({ reason: 'invalid_schema', message: problem })
  }

  return { kind: 'manifest', manifest: toReleaseManifest({ wire: wire.data }), text }
}

function readJson({
  text
}: {
  readonly text: string
}): { readonly ok: true; readonly value: unknown } | { readonly ok: false } {
  try {
    return { ok: true, value: JSON.parse(text) as unknown }
  } catch {
    return { ok: false }
  }
}

function manifestError({
  reason,
  message
}: {
  readonly reason: ManifestErrorReason
  readonly message: string
}): ParseReleaseManifestResult {
  return { kind: 'error', error: { reason, message } }
}

function describeZodIssues({ error }: { readonly error: z.ZodError }): string {
  return error.issues
    .map((issue) => `${issue.path.join('.') || 'manifest'}: ${issue.message}`)
    .join('; ')
}

/**
 * Checks what the schema cannot: `latest` must be a listed version, and every file path must sit in its own
 * version folder with a safe file name. Returns the first problem, or null when the manifest is consistent.
 */
function findCrossFieldProblem({ wire }: { readonly wire: WireManifest }): string | null {
  if (!Object.hasOwn(wire.versions, wire.latest)) {
    return `latest ${wire.latest} is not a listed version.`
  }
  for (const [version, wireVersion] of Object.entries(wire.versions)) {
    for (const platformKey of PLATFORM_KEYS) {
      const wireFile: WireFile | undefined = wireVersion.files[platformKey]
      if (wireFile === undefined) {
        continue
      }
      if (fileNameInVersion({ version, path: wireFile.path }) === null) {
        return `${version} ${platformKey}: path must be desktop/${version}/<file name>, got ${wireFile.path}.`
      }
    }
  }
  return null
}

/** The file name of `path` when `path` is `desktop/<version>/<file name>` with a safe name; otherwise null. */
function fileNameInVersion({ version, path }: { readonly version: string; readonly path: string }): string | null {
  const folderPrefix: string = `desktop/${version}/`
  if (!path.startsWith(folderPrefix)) {
    return null
  }
  const fileName: string = path.slice(folderPrefix.length)
  return FILE_NAME_PATTERN.test(fileName) ? fileName : null
}

/** Converts a checked wire manifest to the domain shape. Call only after `findCrossFieldProblem` passed. */
function toReleaseManifest({ wire }: { readonly wire: WireManifest }): ReleaseManifest {
  const versions: Map<string, ReleaseVersion> = new Map<string, ReleaseVersion>()
  for (const [version, wireVersion] of Object.entries(wire.versions)) {
    versions.set(version, toReleaseVersion({ version, wireVersion }))
  }
  return { latest: wire.latest, versions }
}

function toReleaseVersion({
  version,
  wireVersion
}: {
  readonly version: string
  readonly wireVersion: WireVersion
}): ReleaseVersion {
  const files: Map<PlatformKey, ReleaseFile> = new Map<PlatformKey, ReleaseFile>()
  for (const platformKey of PLATFORM_KEYS) {
    const wireFile: WireFile | undefined = wireVersion.files[platformKey]
    if (wireFile === undefined) {
      continue
    }
    files.set(platformKey, toReleaseFile({ wireFile }))
  }
  return {
    version,
    publishedAt: wireVersion.published_at,
    commit: wireVersion.commit,
    files
  }
}

function toReleaseFile({ wireFile }: { readonly wireFile: WireFile }): ReleaseFile {
  const lastSlashAt: number = wireFile.path.lastIndexOf('/')
  return {
    objectKey: wireFile.path,
    fileName: wireFile.path.slice(lastSlashAt + 1),
    bytes: wireFile.bytes,
    sha256: wireFile.sha256
  }
}
