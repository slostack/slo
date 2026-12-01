/**
 * The Slo Desktop downloads Worker (`slo-desktop-downloads`, 113.a.2.14 §4.4, §9). It serves
 * `get-slo.sh/desktop*` from the private `slo-desktop` R2 bucket.
 *
 * This file is the only I/O. The decisions live in `downloadRoutes.ts` and the HTML in `downloadPage.ts`;
 * this file reads the manifest for each request and maps each route kind to one Response. R2 reads are strongly
 * consistent, so a manifest write is visible on the next request.
 */
import { detectVisitorPlatform, renderDownloadPage } from './downloadPage'
import { routeDownloadRequest, type DownloadRoute, type ReleaseManifestState } from './downloadRoutes'
import { parseReleaseManifest, type ParseReleaseManifestResult } from './releaseManifest'

/** R2 key of the release manifest (§4.2). */
const RELEASE_MANIFEST_KEY: string = 'desktop/releases.json'

/**
 * The part of an R2 object this Worker uses. Matches the R2 binding's shape, so no `@cloudflare/workers-types`
 * dependency is needed.
 */
export interface DesktopBucketObject {
  readonly body: ReadableStream
  text(): Promise<string>
}

/** The part of the R2 bucket binding this Worker uses: reads only. */
export interface DesktopBucket {
  get(key: string): Promise<DesktopBucketObject | null>
}

/** The Worker's bindings. `DESKTOP_BUCKET` is declared in `wrangler.jsonc`. */
export interface DownloadsWorkerEnv {
  readonly DESKTOP_BUCKET: DesktopBucket
}

/** Answers one request. Read-only: nothing is written to R2. */
export async function handleDownloadRequest({
  request,
  env
}: {
  readonly request: Request
  readonly env: DownloadsWorkerEnv
}): Promise<Response> {
  const manifest: ReleaseManifestState = await readReleaseManifestState({ bucket: env.DESKTOP_BUCKET })
  const route: DownloadRoute = routeDownloadRequest({
    method: request.method,
    path: new URL(request.url).pathname,
    manifest
  })
  return answerRoute({ route, request, bucket: env.DESKTOP_BUCKET })
}

export default {
  async fetch(request: Request, env: DownloadsWorkerEnv): Promise<Response> {
    return handleDownloadRequest({ request, env })
  }
}

async function readReleaseManifestState({
  bucket
}: {
  readonly bucket: DesktopBucket
}): Promise<ReleaseManifestState> {
  const manifestObject: DesktopBucketObject | null = await bucket.get(RELEASE_MANIFEST_KEY)
  if (manifestObject === null) {
    return { kind: 'missing' }
  }
  const result: ParseReleaseManifestResult = parseReleaseManifest({ text: await manifestObject.text() })
  if (result.kind === 'error') {
    console.error(
      `slo-desktop-downloads: ${RELEASE_MANIFEST_KEY} rejected (${result.error.reason}): ${result.error.message}`
    )
  }
  return result
}

async function answerRoute({
  route,
  request,
  bucket
}: {
  readonly route: DownloadRoute
  readonly request: Request
  readonly bucket: DesktopBucket
}): Promise<Response> {
  const omitBody: boolean = request.method === 'HEAD'
  switch (route.kind) {
    case 'page':
      return htmlResponse({
        html: renderDownloadPage({
          manifest: route.manifest,
          visitorPlatform: detectVisitorPlatform({ userAgent: request.headers.get('user-agent') })
        }),
        omitBody
      })
    case 'manifest':
      return new Response(omitBody ? null : route.text, {
        headers: { 'content-type': 'application/json', 'cache-control': 'no-store' }
      })
    case 'redirect':
      return new Response(null, {
        status: 302,
        headers: { location: route.location, 'cache-control': 'no-store' }
      })
    case 'file':
      return fileResponse({ route, bucket, omitBody })
    case 'notFound':
      return textResponse({ status: 404, message: route.message, omitBody })
    case 'methodNotAllowed':
      return textResponse({ status: 405, message: 'Method not allowed.', omitBody, headers: { allow: route.allow } })
    case 'manifestInvalid':
      return textResponse({ status: 500, message: 'The Slo Desktop release manifest is invalid.', omitBody })
    default: {
      const unhandled: never = route
      throw new Error(`unhandled download route: ${JSON.stringify(unhandled)}`)
    }
  }
}

async function fileResponse({
  route,
  bucket,
  omitBody
}: {
  readonly route: Extract<DownloadRoute, { readonly kind: 'file' }>
  readonly bucket: DesktopBucket
  readonly omitBody: boolean
}): Promise<Response> {
  const fileObject: DesktopBucketObject | null = await bucket.get(route.objectKey)
  if (fileObject === null) {
    console.error(
      `slo-desktop-downloads: ${route.objectKey} is listed in ${RELEASE_MANIFEST_KEY} but missing from the bucket.`
    )
    return textResponse({ status: 500, message: 'The Slo Desktop file is unavailable.', omitBody })
  }
  return new Response(omitBody ? null : fileObject.body, {
    status: 200,
    headers: {
      'content-type': route.contentType,
      'content-disposition': `attachment; filename="${route.fileName}"`,
      'content-length': String(route.bytes),
      etag: `"${route.sha256}"`,
      'cache-control': 'public, max-age=31536000, immutable'
    }
  })
}

function htmlResponse({ html, omitBody }: { readonly html: string; readonly omitBody: boolean }): Response {
  return new Response(omitBody ? null : html, {
    headers: { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' }
  })
}

/** Plain-text answers. Errors are never cached, so a page that is 404 now is not 404 for an hour later. */
function textResponse({
  status,
  message,
  omitBody,
  headers = {}
}: {
  readonly status: number
  readonly message: string
  readonly omitBody: boolean
  readonly headers?: Readonly<Record<string, string>>
}): Response {
  return new Response(omitBody ? null : message, {
    status,
    headers: { 'content-type': 'text/plain; charset=utf-8', 'cache-control': 'no-store', ...headers }
  })
}
