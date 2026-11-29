import type { SessionRef } from '../../../shared/contract'
import { ChatTranscript } from '../chat/chatTranscript'
import { sessionKeyOf } from '../nodes/sessionRef'

interface TranscriptEntry {
  /** A copy of the reference the transcript was created for, so the book never holds a larger session object. */
  readonly session: SessionRef
  readonly transcript: ChatTranscript
}

/**
 * One ChatTranscript per session reference, kept while the app runs (113.a.2.9 §7.5). Two sessions
 * with the same session id on two nodes are two transcripts. Switching sessions keeps each session's
 * pending prompt bubbles, so a receipt that arrives while the user is elsewhere still lands in the
 * right transcript. Re-selecting a session re-applies its history into the same transcript.
 */
export class TranscriptBook {
  private readonly entryByKey: Map<string, TranscriptEntry> = new Map()

  /** Returns the session's transcript, creating an empty one on first use. */
  transcriptFor(session: SessionRef): ChatTranscript {
    const key: string = sessionKeyOf(session)
    const existing: TranscriptEntry | undefined = this.entryByKey.get(key)
    if (existing !== undefined) return existing.transcript
    const created: ChatTranscript = new ChatTranscript()
    this.entryByKey.set(key, { session: { nodeId: session.nodeId, sessionId: session.sessionId }, transcript: created })
    return created
  }

  /** Every session that has a transcript. Used to settle unknown prompts when a node returns. */
  sessionRefs(): SessionRef[] {
    return [...this.entryByKey.values()].map((entry: TranscriptEntry): SessionRef => ({ ...entry.session }))
  }
}
