// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type PromptReceipt, type SessionRef, type SidebarSession } from '../src/shared/contract'
import type { PendingPromptState } from '../src/renderer/src/chat/chatTranscript'
import type { ComposerSubmission } from '../src/renderer/src/chat/composer'
import { PromptDispatcher, RECEIPT_RECHECK_DELAY_MS } from '../src/renderer/src/app/promptDispatcher'
import { TranscriptBook } from '../src/renderer/src/app/transcriptBook'
import { buildSidebarSession, createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/** 113.a.2.2 §5.6 rule 6: an unknown prompt is settled by its receipt, never left unknown while the helper answers. */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f51'
const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
const CLIENT_MESSAGE_ID: string = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f70'
const PROMPT_TEXT: string = 'List the files here'
const NOT_RECEIVED_MESSAGE: string = 'Slo did not receive this prompt.'

const LOCAL_REF: SessionRef = { nodeId: LOCAL_NODE_ID, sessionId: SESSION_ID }
const REMOTE_REF: SessionRef = { nodeId: REMOTE_NODE_ID, sessionId: SESSION_ID }
const LIVE_SESSION: SidebarSession = buildSidebarSession({ sessionId: SESSION_ID, label: 'Refactor parser', availability: 'live' })
const SUBMISSION: ComposerSubmission = { text: PROMPT_TEXT, clientMessageId: CLIENT_MESSAGE_ID }

function receiptIn(state: PromptReceipt['state']): PromptReceipt {
  return { clientMessageId: CLIENT_MESSAGE_ID, sessionId: SESSION_ID, state, messageIndex: 1, cancelReason: null }
}

/** A transcript of one session on one node whose one prompt is `unknown`, as after a helper timeout. */
function transcriptsWithUnknownPrompt({ session }: { readonly session: SessionRef }): TranscriptBook {
  const transcripts: TranscriptBook = new TranscriptBook()
  const transcript = transcripts.transcriptFor(session)
  transcript.addPendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, text: PROMPT_TEXT })
  transcript.updatePendingPrompt({ clientMessageId: CLIENT_MESSAGE_ID, state: 'unknown', message: null })
  return transcripts
}

function promptState(transcripts: TranscriptBook, { session }: { readonly session: SessionRef }): { state: PendingPromptState; message: string | null } | undefined {
  const entry = transcripts.transcriptFor(session).entries()[0]
  if (entry?.kind !== 'pending-user' && entry?.kind !== 'user') return undefined
  return entry.delivery ?? undefined
}

describe('PromptDispatcher recovery after Reconnect (113.a.2.2 §5.6 rule 6)', () => {
  let scripted: ScriptedDesktopBridge

  beforeEach(() => {
    scripted = createScriptedBridge({ sessions: [LIVE_SESSION] })
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('shows the receipt state of an unknown prompt after recovery', async () => {
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => receiptIn('answered')
    const transcripts: TranscriptBook = transcriptsWithUnknownPrompt({ session: LOCAL_REF })
    const dispatcher: PromptDispatcher = new PromptDispatcher({ bridge: scripted.bridge, transcripts, onTranscriptChange: () => undefined })

    await dispatcher.reconcileUnknownPrompts({ nodeId: LOCAL_NODE_ID })

    expect(scripted.callsTo('getPromptReceipt').map((call) => call.input)).toEqual([
      { clientMessageId: CLIENT_MESSAGE_ID, nodeId: LOCAL_NODE_ID }
    ])
    expect(promptState(transcripts, { session: LOCAL_REF })).toEqual({ state: 'answered', message: null })
  })

  it('marks an unknown prompt failed when the helper has no record of it', async () => {
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => {
      throw new DesktopBridgeError({ code: 'prompt_not_found', message: 'Prompt not found.' })
    }
    const transcripts: TranscriptBook = transcriptsWithUnknownPrompt({ session: LOCAL_REF })
    const dispatcher: PromptDispatcher = new PromptDispatcher({ bridge: scripted.bridge, transcripts, onTranscriptChange: () => undefined })

    await dispatcher.reconcileUnknownPrompts({ nodeId: LOCAL_NODE_ID })

    expect(promptState(transcripts, { session: LOCAL_REF })).toEqual({ state: 'failed', message: NOT_RECEIVED_MESSAGE })
  })

  it('leaves an unknown prompt unknown when the helper cannot answer yet', async () => {
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: 'The Slo helper is not running.' })
    }
    const transcripts: TranscriptBook = transcriptsWithUnknownPrompt({ session: LOCAL_REF })
    const dispatcher: PromptDispatcher = new PromptDispatcher({ bridge: scripted.bridge, transcripts, onTranscriptChange: () => undefined })

    await dispatcher.reconcileUnknownPrompts({ nodeId: LOCAL_NODE_ID })

    expect(promptState(transcripts, { session: LOCAL_REF })).toEqual({ state: 'unknown', message: null })
  })

  it('WHEN node B returns THEN unknown prompts of node A are not asked for, and node A settles them when it returns', async () => {
    const remoteSession: SidebarSession = buildSidebarSession({
      sessionId: SESSION_ID,
      label: 'Refactor parser',
      availability: 'live',
      nodeId: REMOTE_NODE_ID
    })
    scripted = createScriptedBridge({ sessions: [LIVE_SESSION, remoteSession] })
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => receiptIn('answered')
    const transcripts: TranscriptBook = transcriptsWithUnknownPrompt({ session: REMOTE_REF })
    const dispatcher: PromptDispatcher = new PromptDispatcher({ bridge: scripted.bridge, transcripts, onTranscriptChange: () => undefined })

    await dispatcher.reconcileUnknownPrompts({ nodeId: LOCAL_NODE_ID })

    expect(scripted.callsTo('getPromptReceipt')).toHaveLength(0)
    expect(promptState(transcripts, { session: REMOTE_REF })).toEqual({ state: 'unknown', message: null })

    await dispatcher.reconcileUnknownPrompts({ nodeId: REMOTE_NODE_ID })

    expect(scripted.callsTo('getPromptReceipt').map((call) => call.input)).toEqual([
      { clientMessageId: CLIENT_MESSAGE_ID, nodeId: REMOTE_NODE_ID }
    ])
    expect(promptState(transcripts, { session: REMOTE_REF })).toEqual({ state: 'answered', message: null })
  })
})

describe('PromptDispatcher settles prompts that history replaced', () => {
  it('asks for the receipt of each replaced prompt and shows its state', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [LIVE_SESSION] })
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => receiptIn('accepted')
    const transcripts: TranscriptBook = transcriptsWithUnknownPrompt({ session: LOCAL_REF })
    const dispatcher: PromptDispatcher = new PromptDispatcher({ bridge: scripted.bridge, transcripts, onTranscriptChange: () => undefined })

    await dispatcher.settleReplacedPrompts({ session: LOCAL_REF, clientMessageIds: [CLIENT_MESSAGE_ID] })

    expect(scripted.callsTo('getPromptReceipt')).toHaveLength(1)
    expect(promptState(transcripts, { session: LOCAL_REF })).toEqual({ state: 'accepted', message: null })
  })
})

describe('PromptDispatcher re-query after a helper timeout', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  it('asks for the receipt once, a few seconds after a helper timeout marks the prompt unknown', async () => {
    vi.useFakeTimers()
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [LIVE_SESSION] })
    scripted.script.sendPrompt = async (): Promise<never> => {
      throw new DesktopBridgeError({ code: 'helper_timeout', message: 'The Slo helper did not answer in time.' })
    }
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => receiptIn('queued')
    const transcripts: TranscriptBook = new TranscriptBook()
    const dispatcher: PromptDispatcher = new PromptDispatcher({ bridge: scripted.bridge, transcripts, onTranscriptChange: () => undefined })

    await dispatcher.send({ session: LIVE_SESSION, submission: SUBMISSION })
    expect(promptState(transcripts, { session: LOCAL_REF })?.state).toBe('unknown')
    expect(scripted.callsTo('getPromptReceipt')).toHaveLength(0)

    await vi.advanceTimersByTimeAsync(RECEIPT_RECHECK_DELAY_MS)
    await vi.advanceTimersByTimeAsync(RECEIPT_RECHECK_DELAY_MS)

    expect(scripted.callsTo('getPromptReceipt')).toHaveLength(1)
    expect(promptState(transcripts, { session: LOCAL_REF })).toEqual({ state: 'queued', message: null })
  })
})
