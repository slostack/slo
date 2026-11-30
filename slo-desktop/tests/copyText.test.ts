import { afterEach, describe, expect, it, vi } from 'vitest'
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import { COPY_TEXT_MAX_BYTES, CopyTextInputSchema, IpcChannel, type BridgeResult } from '../src/shared/contract'

/**
 * 113.a.2.7 §6: `copyText` crosses preload -> IPC -> main -> clipboard. Electron is faked at its
 * boundary; the real contract schema, preload envelope code and IPC handler run.
 */

type Handler = (event: IpcMainInvokeEvent, payload: unknown) => Promise<BridgeResult<null>>

const electronFake = vi.hoisted(() => ({
  handlers: new Map<string, unknown>(),
  writtenTexts: [] as string[],
  invoke: vi.fn(),
  exposed: {} as Record<string, unknown>
}))

vi.mock('electron', () => ({
  clipboard: { writeText: (text: string): void => void electronFake.writtenTexts.push(text) },
  ipcMain: {
    handle: (channel: string, handler: unknown): void => void electronFake.handlers.set(channel, handler),
    removeHandler: (channel: string): void => void electronFake.handlers.delete(channel)
  },
  ipcRenderer: { invoke: electronFake.invoke, on: vi.fn(), removeListener: vi.fn() },
  contextBridge: { exposeInMainWorld: (name: string, api: unknown): void => void (electronFake.exposed[name] = api) }
}))

afterEach(() => {
  electronFake.handlers.clear()
  electronFake.writtenTexts.length = 0
  electronFake.invoke.mockReset()
})

describe('CopyTextInputSchema', () => {
  it('accepts text up to 2 MiB, the size of the largest helper frame', () => {
    expect(COPY_TEXT_MAX_BYTES).toBe(2_097_152)
    expect(CopyTextInputSchema.safeParse({ text: 'a'.repeat(COPY_TEXT_MAX_BYTES) }).success).toBe(true)
  })

  it('accepts a code block or a diff of 1 MiB (113.a.2.10 §4)', () => {
    expect(CopyTextInputSchema.safeParse({ text: 'a'.repeat(1_048_576) }).success).toBe(true)
  })

  it('rejects text over 2 MiB, counting UTF-8 bytes rather than characters', () => {
    expect(CopyTextInputSchema.safeParse({ text: 'a'.repeat(COPY_TEXT_MAX_BYTES + 1) }).success).toBe(false)
    expect(CopyTextInputSchema.safeParse({ text: 'é'.repeat(COPY_TEXT_MAX_BYTES / 2 + 1) }).success).toBe(false)
  })

  it('rejects a payload that is not a string', () => {
    expect(CopyTextInputSchema.safeParse({ text: 7 }).success).toBe(false)
  })
})

describe('registerSessionIpc copyText handler', () => {
  const MAIN_FRAME = { routingId: 1, processId: 100 }

  async function registerAndGetHandler(): Promise<{ readonly handler: Handler; readonly event: IpcMainInvokeEvent }> {
    const { registerSessionIpc } = await import('../src/main/ipc/registerSessionIpc')
    const webContents = { mainFrame: MAIN_FRAME, on: vi.fn() }
    const window = { webContents } as unknown as BrowserWindow
    registerSessionIpc({
      window,
      helperFor: () => {
        throw new Error('copyText must not use the helper')
      },
      catalog: {} as never,
      reconnect: async () => undefined,
      remoteSessions: () => []
    })
    const event = { sender: webContents, senderFrame: { ...MAIN_FRAME } } as unknown as IpcMainInvokeEvent
    return { handler: electronFake.handlers.get(IpcChannel.copyText) as Handler, event }
  }

  it('writes the text to the clipboard and answers with a success envelope', async () => {
    const { handler, event } = await registerAndGetHandler()

    const result = await handler(event, { text: 'session-id' })

    expect(result).toEqual({ ok: true, value: null })
    expect(electronFake.writtenTexts).toEqual(['session-id'])
  })

  it('refuses text over 2 MiB with invalid_request and writes nothing', async () => {
    const { handler, event } = await registerAndGetHandler()

    const result = await handler(event, { text: 'a'.repeat(COPY_TEXT_MAX_BYTES + 1) })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
    expect(electronFake.writtenTexts).toEqual([])
  })

  it('refuses a payload that is not a string with invalid_request', async () => {
    const { handler, event } = await registerAndGetHandler()

    const result = await handler(event, { text: { nested: true } })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
    expect(electronFake.writtenTexts).toEqual([])
  })

  it('refuses a request from another frame with invalid_sender and writes nothing', async () => {
    const { handler, event } = await registerAndGetHandler()
    const foreignEvent = { ...event, senderFrame: { routingId: 9, processId: 9 } } as unknown as IpcMainInvokeEvent

    const result = await handler(foreignEvent, { text: 'x' })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_sender' } })
    expect(electronFake.writtenTexts).toEqual([])
  })
})

describe('preload copyText', () => {
  it('invokes the copy channel with the text and resolves to an undefined-valued envelope', async () => {
    await import('../src/preload/index')
    const bridge = electronFake.exposed.sloDesktop as { copyText(input: { text: string }): Promise<BridgeResult<void>> }
    electronFake.invoke.mockResolvedValue({ ok: true, value: null })

    const result = await bridge.copyText({ text: 'session-id' })

    expect(electronFake.invoke).toHaveBeenCalledWith(IpcChannel.copyText, { text: 'session-id' })
    expect(result).toEqual({ ok: true, value: undefined })
  })

  it('passes a failure envelope through with its code', async () => {
    await import('../src/preload/index')
    const bridge = electronFake.exposed.sloDesktop as { copyText(input: { text: string }): Promise<BridgeResult<void>> }
    electronFake.invoke.mockResolvedValue({ ok: false, error: { code: 'invalid_request', message: 'too long' } })

    const result = await bridge.copyText({ text: 'x' })

    expect(result).toEqual({ ok: false, error: { code: 'invalid_request', message: 'too long' } })
  })
})
