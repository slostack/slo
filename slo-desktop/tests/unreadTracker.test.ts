import { describe, expect, it } from 'vitest'
import { UnreadTracker } from '../src/renderer/src/session/unreadTracker'

/** 114 §5.4: which tabs show the violet unread dot. */

const TAB: string = 'local:20000000-0000-4000-8000-000000000000'
const EARLY: string = '2026-12-01T10:00:00Z'
const LATE: string = '2026-12-01T10:05:00Z'

describe('UnreadTracker', () => {
  it('marks a followed tab unread when its sequence rose while it was not active', () => {
    const tracker: UnreadTracker = new UnreadTracker()
    tracker.markSeen({ sessionKey: TAB, marker: { sequence: 4, updatedAt: EARLY } })

    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: 4, updatedAt: EARLY }, isActive: false })).toBe(false)
    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: 6, updatedAt: EARLY }, isActive: false })).toBe(true)
  })

  it('never marks the active tab unread', () => {
    const tracker: UnreadTracker = new UnreadTracker()

    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: 9, updatedAt: LATE }, isActive: true })).toBe(false)
  })

  it('clears the dot when the tab is marked seen', () => {
    const tracker: UnreadTracker = new UnreadTracker()
    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: 3, updatedAt: EARLY }, isActive: false })).toBe(true)

    tracker.markSeen({ sessionKey: TAB, marker: { sequence: 3, updatedAt: EARLY } })

    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: 3, updatedAt: EARLY }, isActive: false })).toBe(false)
  })

  it('uses updatedAt for a tab that is not followed, from the first time it is seen in the list', () => {
    const tracker: UnreadTracker = new UnreadTracker()

    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: null, updatedAt: EARLY }, isActive: false })).toBe(false)
    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: null, updatedAt: EARLY }, isActive: false })).toBe(false)
    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: null, updatedAt: LATE }, isActive: false })).toBe(true)
  })

  it('starts a new followed tab unread only when it has output', () => {
    const tracker: UnreadTracker = new UnreadTracker()

    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: 0, updatedAt: EARLY }, isActive: false })).toBe(false)
    expect(tracker.hasUnread({ sessionKey: TAB, marker: { sequence: 1, updatedAt: EARLY }, isActive: false })).toBe(true)
  })
})
