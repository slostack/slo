// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import type { HelperStatus, NodeConnectionState, SidebarSession } from '../src/shared/contract'
import {
  HEADLESS_SEND_REASON,
  HELPER_STOPPED_REASON,
  NODE_NOT_CONNECTED_REASON,
  NO_SESSION_REASON,
  REMOTE_STOPPED_REASON,
  BACK_TO_MAIN_LABEL,
  SUB_AGENT_READ_ONLY_REASON,
  composerAvailabilityFor,
  type ComposerAvailabilityInput
} from '../src/renderer/src/app/composerAvailability'
import type { ComposerAvailability } from '../src/renderer/src/chat/composer'
import { buildSidebarSession } from './fixtures/scriptedDesktopBridge'

/** 113.a.2.9 §7.3: the composer rules, checked in order. The first rule that matches gives the reason. */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f91'
const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'

function localSession({ availability }: { readonly availability: SidebarSession['availability'] }): SidebarSession {
  return buildSidebarSession({ sessionId: SESSION_ID, label: 'Local work', availability })
}

function remoteSession({ availability }: { readonly availability: SidebarSession['availability'] }): SidebarSession {
  return buildSidebarSession({ sessionId: SESSION_ID, label: 'Remote work', availability, nodeId: REMOTE_NODE_ID })
}

/** The composer for the given facts. Anything not named is the normal case: helper up, node connected, not busy. */
function composerFor(input: Partial<ComposerAvailabilityInput>): ComposerAvailability {
  const normal: ComposerAvailabilityInput = {
    session: null,
    helperStatus: 'connected' satisfies HelperStatus,
    nodeState: 'connected' satisfies NodeConnectionState,
    isBusy: false
  }
  return composerAvailabilityFor({ ...normal, ...input })
}

describe('composer rule 1: the local helper is offline (113.a.2.9 §7.3)', () => {
  it('WHEN the local helper is offline and a local session is selected THEN the composer says Slo helper stopped', () => {
    const availability: ComposerAvailability = composerFor({
      session: localSession({ availability: 'live' }),
      helperStatus: 'offline'
    })

    expect(availability).toEqual({ enabled: false, reason: HELPER_STOPPED_REASON })
  })

  it('WHEN the local helper is offline and no session is selected THEN the helper message wins over the select message', () => {
    const availability: ComposerAvailability = composerFor({ session: null, helperStatus: 'offline' })

    expect(availability).toEqual({ enabled: false, reason: HELPER_STOPPED_REASON })
  })

  it('WHEN the local helper is offline and a live remote session is selected THEN the composer stays enabled', () => {
    const availability: ComposerAvailability = composerFor({
      session: remoteSession({ availability: 'live' }),
      helperStatus: 'offline'
    })

    expect(availability).toEqual({ enabled: true, reason: null })
  })
})

describe('composer rule 2: no session is selected', () => {
  it('WHEN no session is selected THEN the composer says to select a session', () => {
    const availability: ComposerAvailability = composerFor({ session: null })

    expect(availability).toEqual({ enabled: false, reason: NO_SESSION_REASON })
  })
})

describe('composer rule 3: the remote node of the selected session is not connected', () => {
  it.each(['connecting', 'failed', 'disconnected'] as const)(
    'WHEN the remote node is %s THEN the composer says This node is not connected',
    (nodeState: NodeConnectionState) => {
      const availability: ComposerAvailability = composerFor({
        session: remoteSession({ availability: 'live' }),
        nodeState
      })

      expect(availability).toEqual({ enabled: false, reason: NODE_NOT_CONNECTED_REASON })
    }
  )

  it('WHEN the session is local and its node state is not connected THEN the node rule does not apply', () => {
    const availability: ComposerAvailability = composerFor({
      session: localSession({ availability: 'live' }),
      nodeState: 'failed'
    })

    expect(availability).toEqual({ enabled: true, reason: null })
  })
})

describe('composer rules 4 to 7: state of the selected session', () => {
  it('WHEN a remote session is headless and its node is connected THEN the composer says the headless message', () => {
    const availability: ComposerAvailability = composerFor({ session: remoteSession({ availability: 'headless' }) })

    expect(availability).toEqual({ enabled: false, reason: HEADLESS_SEND_REASON })
  })

  it('WHEN a remote session is stopped and its node is connected THEN the composer says it is stopped on a remote node', () => {
    const availability: ComposerAvailability = composerFor({ session: remoteSession({ availability: 'stopped' }) })

    expect(availability).toEqual({ enabled: false, reason: REMOTE_STOPPED_REASON })
  })

  it('WHEN a local session is stopped THEN the composer is enabled, because a send resumes it', () => {
    const availability: ComposerAvailability = composerFor({ session: localSession({ availability: 'stopped' }) })

    expect(availability).toEqual({ enabled: true, reason: null })
  })

  it('WHEN a live remote session has a connected node THEN the composer is enabled', () => {
    const availability: ComposerAvailability = composerFor({ session: remoteSession({ availability: 'live' }) })

    expect(availability).toEqual({ enabled: true, reason: null })
  })

  it('WHEN a resume or stop is in flight THEN the composer is disabled without a reason', () => {
    const availability: ComposerAvailability = composerFor({
      session: localSession({ availability: 'stopped' }),
      isBusy: true
    })

    expect(availability).toEqual({ enabled: false, reason: null })
  })

  it('WHEN the remote node is not connected and a resume is in flight THEN the node reason wins over the busy state', () => {
    const availability: ComposerAvailability = composerFor({
      session: remoteSession({ availability: 'live' }),
      nodeState: 'failed',
      isBusy: true
    })

    expect(availability).toEqual({ enabled: false, reason: NODE_NOT_CONNECTED_REASON })
  })

  it('WHEN a remote session is stopped and the local helper is offline THEN the remote stopped reason shows', () => {
    const availability: ComposerAvailability = composerFor({
      session: remoteSession({ availability: 'stopped' }),
      helperStatus: 'offline'
    })

    expect(availability).toEqual({ enabled: false, reason: REMOTE_STOPPED_REASON })
  })
})

describe('composer in a sub-agent tab (114 §5.6)', () => {
  it('WHEN a sub-agent tab is viewed THEN the composer is read-only with the orchestrator note and Back to Main', () => {
    const availability: ComposerAvailability = composerFor({ session: localSession({ availability: 'live' }), isSubAgentTab: true })

    expect(availability).toEqual({ enabled: false, reason: SUB_AGENT_READ_ONLY_REASON, actionLabel: BACK_TO_MAIN_LABEL })
  })

  it('WHEN a sub-agent tab is viewed while the helper is offline THEN the sub-agent note still wins', () => {
    const availability: ComposerAvailability = composerFor({
      session: localSession({ availability: 'live' }),
      helperStatus: 'offline',
      isSubAgentTab: true
    })

    expect(availability.reason).toBe(SUB_AGENT_READ_ONLY_REASON)
  })

  it('WHEN Main is viewed THEN the usual rules apply', () => {
    expect(composerFor({ session: localSession({ availability: 'live' }), isSubAgentTab: false })).toEqual({ enabled: true, reason: null })
  })
})
