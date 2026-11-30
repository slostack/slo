// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import {
  LOCAL_NODE_ID,
  type NodeConnectionState,
  type NodeFailure,
  type NodeView,
  type SidebarSession
} from '../src/shared/contract'
import {
  buildNodeHeader,
  describeNodeState,
  summarizeNodeSessions
} from '../src/renderer/src/sidebar/nodeSection'
import { buildLocalNodeView, buildSidebarSession } from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.9 §7.1, §9 item 7, A18 and A19: each node header shows its state word, its summary and the
 * actions of its state. A failure shows its message and detail as plain text only.
 */

const DEVBOX_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f41'
const RETRY_AT_ISO: string = '2026-11-28T10:00:05Z'

const UNREACHABLE_FAILURE: NodeFailure = {
  kind: 'unreachable',
  message: 'Could not reach the node. Check the host, port and network.',
  detail: 'ssh: connect to host devbox port 22: Operation timed out',
  willRetry: true
}

function buildRemoteNodeView({
  state,
  failure = null,
  nextAttemptAt = null,
  label = 'devbox'
}: {
  readonly state: NodeConnectionState
  readonly failure?: NodeFailure | null
  readonly nextAttemptAt?: string | null
  readonly label?: string
}): NodeView {
  return {
    nodeId: DEVBOX_ID,
    kind: 'ssh',
    label,
    target: 'sid@devbox.example.com:2222',
    state,
    failure,
    nextAttemptAt,
    sessionsReadAt: null
  }
}

function buildWorkingSession({ sessionId, nodeId }: { readonly sessionId: string; readonly nodeId: string }): SidebarSession {
  return { ...buildSidebarSession({ sessionId, label: 'Migrate billing', availability: 'live', nodeId }), activity: 'working' }
}

function buildIdleSession({ sessionId, label }: { readonly sessionId: string; readonly label: string }): SidebarSession {
  return buildSidebarSession({ sessionId, label, availability: 'headless', nodeId: DEVBOX_ID })
}

function mountHeader({ node, sessions = [] }: { readonly node: NodeView; readonly sessions?: readonly SidebarSession[] }): HTMLElement {
  const header: HTMLElement = buildNodeHeader({ node, sessions })
  document.body.append(header)
  return header
}

interface ButtonView {
  readonly control: string | undefined
  readonly nodeId: string | undefined
  readonly text: string | null
}

function buttonsOf(header: HTMLElement): ButtonView[] {
  return [...header.querySelectorAll<HTMLButtonElement>('button[data-control]')].map((button: HTMLButtonElement): ButtonView => ({
    control: button.dataset.control,
    nodeId: button.dataset.nodeId,
    text: button.textContent
  }))
}

afterEach((): void => {
  document.body.replaceChildren()
})

function pad2({ value }: { readonly value: number }): string {
  return String(value).padStart(2, '0')
}

describe('describeNodeState', () => {
  it('WHEN the node is connected THEN it reads connected', () => {
    expect(describeNodeState({ node: buildRemoteNodeView({ state: 'connected' }) })).toBe('connected')
  })

  it('WHEN the node is connecting THEN it reads connecting with an ellipsis', () => {
    expect(describeNodeState({ node: buildRemoteNodeView({ state: 'connecting' }) })).toBe('connecting…')
  })

  it('WHEN the node is disconnected THEN it reads disconnected', () => {
    expect(describeNodeState({ node: buildRemoteNodeView({ state: 'disconnected' }) })).toBe('disconnected')
  })

  it('WHEN the node failed and a retry is planned THEN it reads retrying', () => {
    const node: NodeView = buildRemoteNodeView({ state: 'failed', failure: UNREACHABLE_FAILURE, nextAttemptAt: RETRY_AT_ISO })

    expect(describeNodeState({ node })).toBe('retrying')
  })

  it('WHEN the node failed and no retry is planned THEN it reads failed', () => {
    const node: NodeView = buildRemoteNodeView({
      state: 'failed',
      failure: { ...UNREACHABLE_FAILURE, kind: 'auth_failed', willRetry: false }
    })

    expect(describeNodeState({ node })).toBe('failed')
  })
})

describe('summarizeNodeSessions', () => {
  it('WHEN the node has no sessions THEN the summary says No sessions', () => {
    expect(summarizeNodeSessions({ sessions: [] })).toBe('No sessions')
  })

  it('WHEN the node has one idle session THEN the summary says 1 session without a working count', () => {
    expect(summarizeNodeSessions({ sessions: [buildIdleSession({ sessionId: SESSION_ID, label: 'Nightly eval' })] })).toBe('1 session')
  })

  it('WHEN three sessions have two working THEN the summary says 3 sessions and 2 working', () => {
    const sessions: SidebarSession[] = [
      buildWorkingSession({ sessionId: SESSION_ID, nodeId: DEVBOX_ID }),
      buildWorkingSession({ sessionId: '1e2f3a4b-5c6d-4e7f-8a9b-0c1d2e3f4a5b', nodeId: DEVBOX_ID }),
      buildIdleSession({ sessionId: '2f3a4b5c-6d7e-4f80-9a1b-1d2e3f4a5b6c', label: 'Nightly eval' })
    ]

    expect(summarizeNodeSessions({ sessions })).toBe('3 sessions · 2 working')
  })

  it('WHEN a stopped session reports working THEN it is not counted as working', () => {
    const stopped: SidebarSession = {
      ...buildSidebarSession({ sessionId: SESSION_ID, label: 'Old run', availability: 'stopped', nodeId: DEVBOX_ID }),
      activity: 'working'
    }

    expect(summarizeNodeSessions({ sessions: [stopped] })).toBe('1 session')
  })
})

describe('buildNodeHeader', () => {
  it('WHEN the node is connected THEN the header shows its summary and offers Disconnect and Remove', () => {
    const header: HTMLElement = mountHeader({
      node: buildRemoteNodeView({ state: 'connected' }),
      sessions: [buildWorkingSession({ sessionId: SESSION_ID, nodeId: DEVBOX_ID })]
    })

    expect(header.textContent).toContain('1 session · 1 working')
    expect(buttonsOf(header)).toEqual([
      { control: 'node-disconnect', nodeId: DEVBOX_ID, text: 'Disconnect' },
      { control: 'node-remove', nodeId: DEVBOX_ID, text: 'Remove' }
    ])
    expect(header.querySelector('.node-header__failure')).toBeNull()
  })

  it('WHEN the node is connecting THEN the header says connecting and offers Disconnect and Remove', () => {
    const header: HTMLElement = mountHeader({ node: buildRemoteNodeView({ state: 'connecting' }) })

    expect(header.textContent).toContain('connecting…')
    expect(buttonsOf(header).map((button: ButtonView): string | null => button.text)).toEqual(['Disconnect', 'Remove'])
  })

  it('WHEN the node is disconnected THEN the header says disconnected and offers Connect and Remove', () => {
    const header: HTMLElement = mountHeader({ node: buildRemoteNodeView({ state: 'disconnected' }) })

    expect(header.textContent).toContain('disconnected')
    expect(buttonsOf(header)).toEqual([
      { control: 'node-connect', nodeId: DEVBOX_ID, text: 'Connect' },
      { control: 'node-remove', nodeId: DEVBOX_ID, text: 'Remove' }
    ])
  })

  it('WHEN the node failed with a retry planned THEN the header says retrying, offers Retry and Remove, and shows when the next try is', () => {
    const header: HTMLElement = mountHeader({
      node: buildRemoteNodeView({ state: 'failed', failure: UNREACHABLE_FAILURE, nextAttemptAt: RETRY_AT_ISO })
    })
    const retryAt: Date = new Date(RETRY_AT_ISO)
    const expectedClock: string = [retryAt.getHours(), retryAt.getMinutes(), retryAt.getSeconds()]
      .map((value: number): string => pad2({ value }))
      .join(':')

    expect(header.textContent).toContain('retrying')
    expect(buttonsOf(header)).toEqual([
      { control: 'node-connect', nodeId: DEVBOX_ID, text: 'Retry' },
      { control: 'node-remove', nodeId: DEVBOX_ID, text: 'Remove' }
    ])
    expect(header.querySelector('.node-header__failure-retry')?.textContent).toBe(`Trying again at ${expectedClock}`)
  })

  it('WHEN the node failed without a retry THEN the header says failed and shows the message and detail but no retry time', () => {
    const header: HTMLElement = mountHeader({
      node: buildRemoteNodeView({
        state: 'failed',
        failure: {
          kind: 'auth_failed',
          message: 'SSH refused the login. Load your key into ssh-agent (ssh-add) or set an identity file, then retry.',
          detail: 'Permission denied (publickey).',
          willRetry: false
        },
        nextAttemptAt: RETRY_AT_ISO
      })
    })

    expect(header.textContent).toContain('failed')
    expect(header.querySelector('.node-header__failure-message')?.textContent).toBe(
      'SSH refused the login. Load your key into ssh-agent (ssh-add) or set an identity file, then retry.'
    )
    expect(header.querySelector('.node-header__failure-detail')?.textContent).toBe('Permission denied (publickey).')
    expect(header.querySelector('.node-header__failure-retry')).toBeNull()
    expect(buttonsOf(header).map((button: ButtonView): string | null => button.text)).toEqual(['Retry', 'Remove'])
  })

  it('WHEN the local node failed THEN the header shows the state word only, because the helper banner already says why', () => {
    const header: HTMLElement = mountHeader({
      node: {
        nodeId: 'local',
        kind: 'local',
        label: 'Local',
        target: null,
        state: 'failed',
        failure: { kind: 'connection_lost', message: 'The Slo helper stopped. Use Reconnect.', detail: null, willRetry: false },
        nextAttemptAt: null,
        sessionsReadAt: null
      }
    })

    expect(header.querySelector('.node-header__state')?.textContent).toBe('failed')
    expect(header.querySelector('.node-header__failure')).toBeNull()
  })

  it('WHEN the local node failed because another desktop helper runs THEN the header shows that message, which the banner does not', () => {
    const header: HTMLElement = mountHeader({
      node: {
        nodeId: 'local',
        kind: 'local',
        label: 'Local',
        target: null,
        state: 'failed',
        failure: {
          kind: 'helper_already_running',
          message: 'A Slo desktop helper is already running on this node.',
          detail: null,
          willRetry: false
        },
        nextAttemptAt: null,
        sessionsReadAt: null
      }
    })

    expect(header.querySelector('.node-header__state')?.textContent).toBe('failed')
    expect(header.querySelector('.node-header__failure-message')?.textContent).toBe(
      'A Slo desktop helper is already running on this node.'
    )
    expect(buttonsOf(header)).toEqual([])
  })

  it('WHEN the local node failed because its helper cannot take the instance lock THEN the header shows the message and the stderr line', () => {
    const header: HTMLElement = mountHeader({
      node: {
        nodeId: 'local',
        kind: 'local',
        label: 'Local',
        target: null,
        state: 'failed',
        failure: {
          kind: 'helper_lock_unavailable',
          message: 'The Slo desktop helper could not take its instance lock on this node.',
          detail: 'slo desktop-helper: cannot take the instance lock /home/dev/.slo/run/desktop-helper.lock: Permission denied',
          willRetry: false
        },
        nextAttemptAt: null,
        sessionsReadAt: null
      }
    })

    expect(header.querySelector('.node-header__failure-message')?.textContent).toBe('The Slo desktop helper could not take its instance lock on this node.')
    expect(header.querySelector('.node-header__failure-detail')?.textContent).toBe('slo desktop-helper: cannot take the instance lock /home/dev/.slo/run/desktop-helper.lock: Permission denied')
  })

  it('WHEN a retry is planned without a next attempt time THEN no retry time is shown', () => {
    const header: HTMLElement = mountHeader({
      node: buildRemoteNodeView({ state: 'failed', failure: UNREACHABLE_FAILURE, nextAttemptAt: null })
    })

    expect(header.querySelector('.node-header__failure-retry')).toBeNull()
  })

  it('WHEN the failure detail holds markup THEN it renders as text and no image element is created', () => {
    const markupDetail: string = '<img src=x onerror=alert(1)>'
    const header: HTMLElement = mountHeader({
      node: buildRemoteNodeView({ state: 'failed', failure: { ...UNREACHABLE_FAILURE, detail: markupDetail } })
    })

    expect(header.querySelector('img')).toBeNull()
    expect(header.querySelector('.node-header__failure-detail')?.textContent).toBe(markupDetail)
  })

  it('WHEN the node is the local node THEN the header offers no actions and names it Local', () => {
    const header: HTMLElement = mountHeader({
      node: buildLocalNodeView(),
      sessions: [buildSidebarSession({ sessionId: SESSION_ID, label: 'Fix tables', availability: 'live' })]
    })

    expect(header.querySelector('.node__name')?.textContent).toBe('Local')
    expect(header.querySelector('.node-header__target')).toBeNull()
    expect(buttonsOf(header)).toEqual([])
  })

  it('WHEN the node is remote THEN the header shows its target as muted text after its label', () => {
    const header: HTMLElement = mountHeader({ node: buildRemoteNodeView({ state: 'connected' }) })

    expect(header.querySelector('.node__name')?.textContent).toBe('devbox')
    expect(header.querySelector('.node-header__target')?.textContent).toBe('sid@devbox.example.com:2222')
  })

  it('WHEN the node is connected with no failure THEN no failure block is shown', () => {
    const header: HTMLElement = mountHeader({ node: buildRemoteNodeView({ state: 'connected', failure: null }) })

    expect(header.querySelector('.node-header__failure')).toBeNull()
  })
})
