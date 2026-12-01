import { afterEach, describe, expect, it, vi } from 'vitest'
import { z } from 'zod'
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import { answerBridgeRequest, parseBridgeInput } from '../src/main/ipc/bridgeRequest'
import { DesktopBridgeError } from '../src/shared/contract'

/** Electron objects are faked at the boundary: only the fields the bridge reads are present. */
interface FakeFrame {
  readonly routingId: number
  readonly processId: number
}

const MAIN_FRAME: FakeFrame = { routingId: 1, processId: 100 }

function createWindow(): BrowserWindow {
  const webContents = { mainFrame: MAIN_FRAME }
  return { webContents } as unknown as BrowserWindow
}

function createEvent(input: { readonly window: BrowserWindow; readonly senderFrame: FakeFrame | null }): IpcMainInvokeEvent {
  return { sender: input.window.webContents, senderFrame: input.senderFrame } as unknown as IpcMainInvokeEvent
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('answerBridgeRequest', () => {
  it('returns the action value when the window main frame sends the request', async () => {
    const window = createWindow()

    const result = await answerBridgeRequest({
      event: createEvent({ window, senderFrame: { ...MAIN_FRAME } }),
      window,
      action: () => 'answer'
    })

    expect(result).toEqual({ ok: true, value: 'answer' })
  })

  it('returns invalid_sender and never runs the action when a sub-frame sends the request', async () => {
    const window = createWindow()
    let actionRan = false

    const result = await answerBridgeRequest({
      event: createEvent({ window, senderFrame: { routingId: 2, processId: 100 } }),
      window,
      action: () => {
        actionRan = true
        return 'answer'
      }
    })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_sender' } })
    expect(actionRan).toBe(false)
  })

  it('returns invalid_sender when the frame belongs to another process with the same routing id', async () => {
    const window = createWindow()

    const result = await answerBridgeRequest({
      event: createEvent({ window, senderFrame: { routingId: 1, processId: 999 } }),
      window,
      action: () => 'answer'
    })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_sender' } })
  })

  it('returns invalid_sender when Electron reports no sender frame', async () => {
    const window = createWindow()

    const result = await answerBridgeRequest({
      event: createEvent({ window, senderFrame: null }),
      window,
      action: () => 'answer'
    })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_sender' } })
  })

  it('keeps the code of a DesktopBridgeError thrown by the action', async () => {
    const window = createWindow()

    const result = await answerBridgeRequest({
      event: createEvent({ window, senderFrame: { ...MAIN_FRAME } }),
      window,
      action: (): never => {
        throw new DesktopBridgeError({ code: 'session_not_found', message: 'Session was not found.' })
      }
    })

    expect(result).toEqual({ ok: false, error: { code: 'session_not_found', message: 'Session was not found.' } })
  })

  it('returns internal_error with a generic message and logs when the action throws an unexpected error', async () => {
    const window = createWindow()
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined)

    const result = await answerBridgeRequest({
      event: createEvent({ window, senderFrame: { ...MAIN_FRAME } }),
      window,
      action: (): never => {
        throw new Error('database path /Users/someone/secret.db')
      }
    })

    expect(result).toEqual({ ok: false, error: { code: 'internal_error', message: 'Slo Desktop hit an unexpected error.' } })
    expect(consoleError).toHaveBeenCalledTimes(1)
  })
})

describe('parseBridgeInput', () => {
  const PayloadSchema = z.object({ sessionId: z.string().uuid() })

  it('returns the parsed payload when it matches the schema', () => {
    const sessionId = '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f'

    expect(parseBridgeInput({ schema: PayloadSchema, payload: { sessionId } })).toEqual({ sessionId })
  })

  it('throws invalid_request when the payload does not match the schema', () => {
    let thrown: unknown = null
    try {
      parseBridgeInput({ schema: PayloadSchema, payload: { sessionId: 'not-a-uuid' } })
    } catch (error: unknown) {
      thrown = error
    }

    expect(thrown).toBeInstanceOf(DesktopBridgeError)
    expect(thrown).toMatchObject({ code: 'invalid_request' })
  })
})
