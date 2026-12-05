// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { ChatView } from '../src/renderer/src/chat/chatView'
import { buildSidebarSession } from './fixtures/scriptedDesktopBridge'

/** 114 §5.9: a tab switch keeps each transcript's scroll position. jsdom has no layout, so the sizes are set by hand. */

const FIRST = buildSidebarSession({ sessionId: '10000000-0000-4000-8000-000000000001', label: 'Main', availability: 'live' })
const SECOND = buildSidebarSession({ sessionId: '10000000-0000-4000-8000-000000000002', label: 'Agent', availability: 'live' })
const CONTENT_HEIGHT_PX: number = 2_000
const VIEW_HEIGHT_PX: number = 400

let view: ChatView | null = null

afterEach(() => {
  view?.dispose()
  view?.element.remove()
  view = null
})

function mountView(): { readonly chat: ChatView; readonly transcript: HTMLElement } {
  const chat: ChatView = new ChatView()
  view = chat
  document.body.append(chat.element)
  const transcript: HTMLElement = chat.element.querySelector<HTMLElement>('.transcript') as HTMLElement
  Object.defineProperty(transcript, 'scrollHeight', { configurable: true, get: (): number => CONTENT_HEIGHT_PX })
  Object.defineProperty(transcript, 'clientHeight', { configurable: true, get: (): number => VIEW_HEIGHT_PX })
  return { chat, transcript }
}

describe('ChatView scroll memory per session', () => {
  it('returns to where the user left a session when it is shown again', () => {
    const { chat, transcript } = mountView()
    chat.render({ session: FIRST, entries: [], notice: null })
    transcript.scrollTop = 300

    chat.render({ session: SECOND, entries: [], notice: null })
    expect(transcript.scrollTop).toBe(CONTENT_HEIGHT_PX)
    chat.render({ session: FIRST, entries: [], notice: null })

    expect(transcript.scrollTop).toBe(300)
  })

  it('returns to the tail of a session that was at its tail when the user left it', () => {
    const { chat, transcript } = mountView()
    chat.render({ session: FIRST, entries: [], notice: null })
    transcript.scrollTop = CONTENT_HEIGHT_PX - VIEW_HEIGHT_PX

    chat.render({ session: SECOND, entries: [], notice: null })
    transcript.scrollTop = 0
    chat.render({ session: FIRST, entries: [], notice: null })

    expect(transcript.scrollTop).toBe(CONTENT_HEIGHT_PX)
  })
})
