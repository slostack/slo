import { describe, expect, it } from 'vitest'
import type { SessionActivity, SessionAvailability, SessionRole, SidebarSession } from '../src/shared/contract'
import { isSessionInProgress } from '../src/renderer/src/sidebar/sessionVisibility'

/** Whether a session is in progress. The finished sub-agent filter was removed with the nested sidebar (114 §5.5). */

const PRIMARY_ID: string = '11111111-1111-4111-8111-111111111111'
const SUB_AGENT_ID: string = '33333333-3333-4333-8333-333333333333'
const UPDATED_AT: string = '2026-11-28T10:00:00Z'

/** A local session. Built here, not from the shared fixture, which imports the DOM app. */
function sessionWith({
  sessionId,
  availability = 'live',
  activity = 'idle',
  sessionRole = 'primary',
  parentSessionId = null
}: {
  readonly sessionId: string
  readonly availability?: SessionAvailability
  readonly activity?: SessionActivity
  readonly sessionRole?: SessionRole
  readonly parentSessionId?: string | null
}): SidebarSession {
  return {
    sessionId,
    nodeId: 'local',
    label: sessionId.slice(0, 4),
    topicName: null,
    shortId: sessionId.slice(0, 8),
    projectPath: '/work/slo',
    projectName: 'slo',
    updatedAt: UPDATED_AT,
    availability,
    activity,
    ownerKind: availability === 'live' ? 'tui' : null,
    parentSessionId,
    sessionRole,
    hidden: false,
    hostedByThisDesktop: false
  }
}

describe('isSessionInProgress', () => {
  it('WHEN a session is live and working THEN it is in progress', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, activity: 'working' }) })).toBe(true)
  })

  it('WHEN a session is live or headless with unknown activity THEN it is in progress, so a session that may run stays visible', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, activity: 'unknown' }) })).toBe(true)
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, availability: 'headless', activity: 'unknown' }) })).toBe(true)
  })

  it('WHEN a session is live and idle THEN it is finished', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, activity: 'idle' }) })).toBe(false)
  })

  it('WHEN a session is stopped THEN it is finished, whatever its activity says', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, availability: 'stopped', activity: 'working' }) })).toBe(false)
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, availability: 'stopped', activity: 'unknown' }) })).toBe(false)
  })
})
