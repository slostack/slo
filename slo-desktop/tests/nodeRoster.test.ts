import { describe, expect, it } from 'vitest'
import { LOCAL_NODE_ID, type NodeConnectionState, type NodeView } from '../src/shared/contract'
import { NodeRoster } from '../src/renderer/src/nodes/nodeRoster'

/**
 * 113.a.2.9 §7.1 and §7.4: the roster keeps the nodes in list order and reports the connection
 * transitions that make the renderer release or resume a follow.
 */

const DEVBOX_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
const BUILD_ID: string = '4c1d2e3f-5a6b-4c7d-8e9f-0a1b2c3d4e5f'
const GPU_ID: string = '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d'

function buildRemoteNodeView({
  nodeId,
  label,
  state
}: {
  readonly nodeId: string
  readonly label: string
  readonly state: NodeConnectionState
}): NodeView {
  return {
    nodeId,
    kind: 'ssh',
    label,
    target: `sid@${label}:22`,
    state,
    failure: null,
    nextAttemptAt: null,
    sessionsReadAt: null
  }
}

function buildLocalView(state: NodeConnectionState = 'connected'): NodeView {
  return {
    nodeId: LOCAL_NODE_ID,
    kind: 'local',
    label: 'Local',
    target: null,
    state,
    failure: null,
    nextAttemptAt: null,
    sessionsReadAt: null
  }
}

function idsOf(roster: NodeRoster): string[] {
  return roster.list().map((node: NodeView): string => node.nodeId)
}

describe('NodeRoster order', () => {
  it('WHEN the nodes are replaced THEN the local node comes first and the remote nodes follow by label', () => {
    const roster: NodeRoster = new NodeRoster()

    roster.replaceAll({
      nodes: [
        buildRemoteNodeView({ nodeId: GPU_ID, label: 'gpu-box', state: 'connected' }),
        buildLocalView(),
        buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connected' })
      ]
    })

    expect(idsOf(roster)).toEqual([LOCAL_NODE_ID, DEVBOX_ID, GPU_ID])
  })

  it('WHEN labels differ only in case THEN they compare as equal and the node id decides the order', () => {
    const roster: NodeRoster = new NodeRoster()

    roster.replaceAll({
      nodes: [
        buildRemoteNodeView({ nodeId: GPU_ID, label: 'Build', state: 'connected' }),
        buildRemoteNodeView({ nodeId: BUILD_ID, label: 'build', state: 'connected' })
      ]
    })

    expect(idsOf(roster)).toEqual([BUILD_ID, GPU_ID])
  })

  it('WHEN a new node is applied THEN it is inserted where the list order puts it', () => {
    const roster: NodeRoster = new NodeRoster()
    roster.replaceAll({ nodes: [buildLocalView(), buildRemoteNodeView({ nodeId: GPU_ID, label: 'gpu-box', state: 'connecting' })] })

    roster.recordNodeView({ node: buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connecting' }) })

    expect(idsOf(roster)).toEqual([LOCAL_NODE_ID, DEVBOX_ID, GPU_ID])
  })

  it('WHEN a node is removed THEN it leaves the list and its state reads as disconnected', () => {
    const roster: NodeRoster = new NodeRoster()
    roster.replaceAll({ nodes: [buildLocalView(), buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connected' })] })

    roster.remove({ nodeId: DEVBOX_ID })

    expect(idsOf(roster)).toEqual([LOCAL_NODE_ID])
    expect(roster.stateOf({ nodeId: DEVBOX_ID })).toBe('disconnected')
    expect(roster.labelOf({ nodeId: DEVBOX_ID })).toBeNull()
  })
})

describe('NodeRoster transitions', () => {
  it('WHEN a node moves from connecting to connected THEN it became connected and did not leave connected', () => {
    const roster: NodeRoster = new NodeRoster()
    roster.replaceAll({ nodes: [buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connecting' })] })

    const transition = roster.recordNodeView({ node: buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connected' }) })

    expect(transition).toEqual({ becameConnected: true, leftConnected: false })
  })

  it('WHEN a connected node fails THEN it left connected and did not become connected', () => {
    const roster: NodeRoster = new NodeRoster()
    roster.replaceAll({ nodes: [buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connected' })] })

    const transition = roster.recordNodeView({ node: buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'failed' }) })

    expect(transition).toEqual({ becameConnected: false, leftConnected: true })
  })

  it('WHEN a connected node is reported connected again THEN neither transition is reported', () => {
    const roster: NodeRoster = new NodeRoster()
    roster.replaceAll({ nodes: [buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connected' })] })

    const transition = roster.recordNodeView({ node: buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connected' }) })

    expect(transition).toEqual({ becameConnected: false, leftConnected: false })
  })

  it('WHEN an unknown node arrives already connected THEN it became connected, because an unknown node was disconnected', () => {
    const roster: NodeRoster = new NodeRoster()

    const transition = roster.recordNodeView({ node: buildRemoteNodeView({ nodeId: GPU_ID, label: 'gpu-box', state: 'connected' }) })

    expect(transition).toEqual({ becameConnected: true, leftConnected: false })
    expect(roster.stateOf({ nodeId: GPU_ID })).toBe('connected')
  })
})

describe('NodeRoster lookups', () => {
  it('WHEN the node is unknown THEN its state reads as disconnected and its label as null', () => {
    const roster: NodeRoster = new NodeRoster()

    expect(roster.stateOf({ nodeId: GPU_ID })).toBe('disconnected')
    expect(roster.labelOf({ nodeId: GPU_ID })).toBeNull()
  })

  it('WHEN the node is known THEN its state and label come from its latest view', () => {
    const roster: NodeRoster = new NodeRoster()
    roster.replaceAll({ nodes: [buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connecting' })] })

    roster.recordNodeView({ node: buildRemoteNodeView({ nodeId: DEVBOX_ID, label: 'devbox', state: 'connected' }) })

    expect(roster.stateOf({ nodeId: DEVBOX_ID })).toBe('connected')
    expect(roster.labelOf({ nodeId: DEVBOX_ID })).toBe('devbox')
  })
})
