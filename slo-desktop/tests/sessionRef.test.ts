import { describe, expect, it } from 'vitest'
import { LOCAL_NODE_ID, type SessionRef } from '../src/shared/contract'
import { isSameSessionRef, sessionKeyOf } from '../src/renderer/src/nodes/sessionRef'

/**
 * 113.a.2.9 §2 and A22: a session is identified by its node and its session id together. The same
 * session id on two nodes is two sessions, so the renderer keys every map by the session key.
 */

const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
const OTHER_REMOTE_NODE_ID: string = '4c1d2e3f-5a6b-4c7d-8e9f-0a1b2c3d4e5f'
const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f41'
const OTHER_SESSION_ID: string = '1e2f3a4b-5c6d-4e7f-8a9b-0c1d2e3f4a5b'

describe('sessionKeyOf', () => {
  it('WHEN a session is given THEN its key is the node id and the session id joined by a colon', () => {
    expect(sessionKeyOf({ nodeId: REMOTE_NODE_ID, sessionId: SESSION_ID })).toBe(`${REMOTE_NODE_ID}:${SESSION_ID}`)
  })

  it('WHEN the same session id is on two nodes THEN the two sessions get two different keys', () => {
    const localKey: string = sessionKeyOf({ nodeId: LOCAL_NODE_ID, sessionId: SESSION_ID })
    const remoteKey: string = sessionKeyOf({ nodeId: REMOTE_NODE_ID, sessionId: SESSION_ID })

    expect(localKey).not.toBe(remoteKey)
  })
})

describe('isSameSessionRef', () => {
  const localRef: SessionRef = { nodeId: LOCAL_NODE_ID, sessionId: SESSION_ID }

  it('WHEN both references are empty THEN they are the same (no selection)', () => {
    expect(isSameSessionRef({ left: null, right: null })).toBe(true)
  })

  it('WHEN only the left reference is empty THEN they are not the same', () => {
    expect(isSameSessionRef({ left: null, right: localRef })).toBe(false)
  })

  it('WHEN only the right reference is empty THEN they are not the same', () => {
    expect(isSameSessionRef({ left: localRef, right: null })).toBe(false)
  })

  it('WHEN the node and the session are equal THEN they are the same session', () => {
    expect(isSameSessionRef({ left: localRef, right: { nodeId: LOCAL_NODE_ID, sessionId: SESSION_ID } })).toBe(true)
  })

  it('WHEN the same session id is on another node THEN they are not the same session', () => {
    expect(isSameSessionRef({ left: localRef, right: { nodeId: REMOTE_NODE_ID, sessionId: SESSION_ID } })).toBe(false)
  })

  it('WHEN the same node holds another session THEN they are not the same session', () => {
    expect(isSameSessionRef({ left: localRef, right: { nodeId: LOCAL_NODE_ID, sessionId: OTHER_SESSION_ID } })).toBe(false)
  })

  it('WHEN two different remote nodes hold the same session id THEN they are not the same session', () => {
    expect(
      isSameSessionRef({
        left: { nodeId: REMOTE_NODE_ID, sessionId: SESSION_ID },
        right: { nodeId: OTHER_REMOTE_NODE_ID, sessionId: SESSION_ID }
      })
    ).toBe(false)
  })
})
