import { fileURLToPath } from 'node:url'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HELPER_REQUEST_TIMEOUT_MS, SloHelperProcess } from '../src/main/helper/sloHelperProcess'

/** Kept apart from `sloHelperProcess.test.ts`, which another change edits at the same time. */

const FAKE_HELPER_PATH: string = fileURLToPath(new URL('./fixtures/fake-helper.mjs', import.meta.url))

const startedHelpers: SloHelperProcess[] = []

afterEach(async () => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  await Promise.all(startedHelpers.splice(0).map((helper: SloHelperProcess) => helper.stop()))
})

/** Starts `fake-helper.mjs silent`, which reads requests and never answers. */
function startSilentHelper(): SloHelperProcess {
  const helper: SloHelperProcess = new SloHelperProcess({
    command: { executable: process.execPath, args: [FAKE_HELPER_PATH, 'silent'] },
    onEvent: (): void => undefined,
    onExit: (): void => undefined
  })
  helper.start()
  startedHelpers.push(helper)
  return helper
}

/** Resolves to the rejection reason, so a test can assert on the error object itself. */
function captureRejection(promise: Promise<unknown>): Promise<unknown> {
  return promise.then(
    (): never => {
      throw new Error('expected the promise to reject')
    },
    (reason: unknown): unknown => reason
  )
}

describe('SloHelperProcess.onStderr (113.a.2.9 §11.3)', () => {
  it('WHEN the helper writes to stderr THEN onStderr receives the chunk', async () => {
    const stderrChunks: string[] = []
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const helper: SloHelperProcess = new SloHelperProcess({
      command: { executable: process.execPath, args: ['-e', "process.stderr.write('helper warning\\n')"] },
      onEvent: (): void => undefined,
      onExit: (): void => undefined,
      onStderr: (chunk: string): void => {
        stderrChunks.push(chunk)
      }
    })
    helper.start()
    startedHelpers.push(helper)

    await vi.waitFor((): void => {
      expect(stderrChunks.join('')).toContain('helper warning')
    })
  })
})

describe('SloHelperProcess.request timeoutMs (113.a.2.9 §11.3)', () => {
  it('WHEN a request sets timeoutMs to 200 and the helper stays silent THEN it rejects with helper_timeout in under one second', async () => {
    const helper: SloHelperProcess = startSilentHelper()
    const requestStartedAt: number = Date.now()

    const reason: unknown = await captureRejection(
      helper.request({ operation: 'list_sessions', payload: {}, timeoutMs: 200 })
    )

    expect(reason).toMatchObject({ code: 'helper_timeout' })
    expect(Date.now() - requestStartedAt).toBeLessThan(1_000)
  })

  it('WHEN a request sets no timeoutMs THEN it is not rejected before HELPER_REQUEST_TIMEOUT_MS, which is 10 seconds', async () => {
    expect(HELPER_REQUEST_TIMEOUT_MS).toBe(10_000)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const helper: SloHelperProcess = startSilentHelper()
    const pendingRejection: Promise<unknown> = captureRejection(
      helper.request({ operation: 'list_sessions', payload: {} })
    )
    let hasRejected: boolean = false
    void pendingRejection.then((): void => {
      hasRejected = true
    })

    await vi.advanceTimersByTimeAsync(HELPER_REQUEST_TIMEOUT_MS - 1)
    expect(hasRejected).toBe(false)

    await vi.advanceTimersByTimeAsync(1)
    expect(await pendingRejection).toMatchObject({ code: 'helper_timeout' })
  })
})
