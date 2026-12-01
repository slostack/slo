import { fileURLToPath } from 'node:url'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { LineProcess, MAX_STDOUT_LINE_CHARS, type LineProcessOptions } from '../src/main/process/lineProcess'

const FAKE_HELPER_PATH: string = fileURLToPath(new URL('./fixtures/fake-helper.mjs', import.meta.url))

describe('LineProcess.onStderr (113.a.2.9 §11.3)', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('WHEN the child writes boom to stderr THEN onStderr receives text containing boom and the log still shows it', async () => {
    const stderrChunks: string[] = []
    const logSpy = vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const lineProcess: LineProcess = new LineProcess({
      name: 'fake-stderr',
      command: { executable: process.execPath, args: ['-e', "process.stderr.write('boom\\n')"] },
      onMessage: (): void => undefined,
      onExit: (): void => undefined,
      onStderr: (chunk: string): void => {
        stderrChunks.push(chunk)
      }
    })
    lineProcess.start()

    await lineProcess.stop({ graceMs: 5_000 })

    expect(stderrChunks.join('')).toContain('boom')
    expect(logSpy).toHaveBeenCalledWith('[fake-stderr] boom')
  })
})

describe('LineProcess.onStdout (113.a.2.11 §5)', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('WHEN the child writes a banner line and then 1 THEN onStdout receives the raw text, banner included, before any line is parsed', async () => {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const stdoutChunks: string[] = []
    const lineProcess: LineProcess = new LineProcess({
      name: 'fake-stdout',
      command: { executable: process.execPath, args: ['-e', "process.stdout.write('banner\\n1\\n')"] },
      onMessage: (): void => undefined,
      onExit: (): void => undefined,
      onStdout: (chunk: string): void => {
        stdoutChunks.push(chunk)
      }
    })
    lineProcess.start()

    await lineProcess.stop({ graceMs: 5_000 })

    expect(stdoutChunks.join('')).toBe('banner\n1\n')
  })
})

describe('LineProcess.stop', () => {
  it('resolves once the child has exited, even while a stray grandchild keeps its stdout open', async () => {
    const exits: { readonly code: number | null }[] = []
    const options: LineProcessOptions = {
      name: 'fake-leak',
      command: { executable: process.execPath, args: [FAKE_HELPER_PATH, 'leak-stdout'] },
      onMessage: (): void => undefined,
      onExit: (input: { readonly code: number | null }): void => {
        exits.push(input)
      }
    }
    const lineProcess: LineProcess = new LineProcess(options)
    lineProcess.start()
    const stopStartedAt: number = Date.now()

    // The SIGTERM grace is long, so only the drain deadline can end this stop early.
    await lineProcess.stop({ graceMs: 10_000 })

    expect(Date.now() - stopStartedAt).toBeLessThan(3_000)
    expect(exits).toEqual([{ code: 0, spawnErrorCode: null }])
  })
})

describe('LineProcess when the executable cannot start', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('WHEN the executable does not exist THEN the exit carries a null code and the spawn error code ENOENT', async () => {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const exits: { readonly code: number | null; readonly spawnErrorCode: string | null }[] = []
    const lineProcess: LineProcess = new LineProcess({
      name: 'fake-missing',
      command: { executable: '/nonexistent/slo-line-process-binary', args: [] },
      onMessage: (): void => undefined,
      onExit: (input: { readonly code: number | null; readonly spawnErrorCode: string | null }): void => {
        exits.push(input)
      }
    })

    lineProcess.start()

    await vi.waitFor((): void => {
      expect(exits).toEqual([{ code: null, spawnErrorCode: 'ENOENT' }])
    })
  })
})

describe('LineProcess stdout line limit (113.a.2.9 §9 item 9)', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  /** Runs a child that writes `script`'s output and returns the messages delivered before it exited. */
  async function messagesFrom({ script }: { readonly script: string }): Promise<unknown[]> {
    vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const messages: unknown[] = []
    const exited: Promise<void> = new Promise<void>((resolve: () => void): void => {
      const lineProcess: LineProcess = new LineProcess({
        name: 'fake-long-line',
        command: { executable: process.execPath, args: ['-e', script] },
        onMessage: (message: unknown): void => {
          messages.push(message)
        },
        onExit: (): void => resolve()
      })
      lineProcess.start()
    })
    await exited
    return messages
  }

  it('WHEN a stdout line is longer than the limit THEN that line is dropped and the next line is still delivered', async () => {
    const oversizedFrame: string = `JSON.stringify({ text: 'x'.repeat(${MAX_STDOUT_LINE_CHARS}) })`

    const messages: unknown[] = await messagesFrom({
      script: `process.stdout.write(${oversizedFrame} + '\\n' + JSON.stringify({ after: 'long line' }) + '\\n')`
    })

    expect(messages).toEqual([{ after: 'long line' }])
  })

  it('WHEN a stdout line is exactly at the limit THEN it is delivered', async () => {
    const envelopeChars: number = JSON.stringify({ text: '' }).length
    const frameAtLimit: string = `JSON.stringify({ text: 'x'.repeat(${MAX_STDOUT_LINE_CHARS - envelopeChars}) })`

    const messages: unknown[] = await messagesFrom({ script: `process.stdout.write(${frameAtLimit} + '\\n')` })

    expect(messages).toHaveLength(1)
  })

  it('WHEN the child ends in the middle of an oversized line THEN nothing of that line is delivered', async () => {
    const messages: unknown[] = await messagesFrom({
      script: `process.stdout.write('[' + '1,'.repeat(${MAX_STDOUT_LINE_CHARS}) + '1]')`
    })

    expect(messages).toEqual([])
  })
})
