import { describe, expect, it } from 'vitest'
import type { ZodTypeAny } from 'zod'
import {
  AddRemoteNodeInputSchema,
  DesktopErrorCodeSchema,
  GetPromptReceiptInputSchema,
  GetSettingsReceiptInputSchema,
  IpcChannel,
  NODE_LABEL_MAX_CHARS,
  NodeIdSchema,
  NodeViewSchema,
  ReadSessionHistoryInputSchema,
  RemoteNodeReferenceInputSchema,
  RequestSessionSettingsInputSchema,
  SendPromptInputSchema,
  SessionReferenceInputSchema,
  SessionRefSchema,
  SidebarSessionSchema
} from '../src/shared/contract'

/** 113.a.2.9 §4.1, §6 and §11.2: the node address, node ids and the optional `nodeId` on session inputs. */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const CLIENT_REQUEST_ID: string = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f72'
const CLIENT_MESSAGE_ID: string = '3f8a1b2c-4d5e-4f60-8a7b-9c0d1e2f3a4b'
const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'

const HOST_ONLY_ADDRESS = {
  label: 'devbox',
  sshHost: 'devbox',
  sshPort: null,
  sshUser: null,
  identityFile: null,
  sloPath: null
}

describe('AddRemoteNodeInputSchema', () => {
  it('WHEN only the host is given THEN the address is accepted with the other fields null', () => {
    expect(AddRemoteNodeInputSchema.parse(HOST_ONLY_ADDRESS)).toEqual(HOST_ONLY_ADDRESS)
  })

  it('WHEN every field is given THEN the full address is accepted', () => {
    const fullAddress = {
      label: 'gpu-box',
      sshHost: 'gpu-box.internal',
      sshPort: 2222,
      sshUser: 'sid',
      identityFile: '~/.ssh/id_ed25519',
      sloPath: '~/.local/bin/slo'
    }

    expect(AddRemoteNodeInputSchema.parse(fullAddress)).toEqual(fullAddress)
  })

  it.each([
    { description: 'an IPv6 address with letters and digits', sshHost: '2001:db8::1' },
    { description: 'an IPv4 address', sshHost: '192.168.1.20' },
    { description: 'an alias with an underscore', sshHost: 'build_server' },
    { description: 'a host name of 253 characters, the longest allowed', sshHost: 'a'.repeat(253) }
  ])('WHEN the host is $description THEN the add input is accepted', ({ sshHost }: { readonly sshHost: string }) => {
    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, sshHost }).success).toBe(true)
  })

  it('WHEN the label has surrounding spaces THEN the label is trimmed before it is stored', () => {
    expect(AddRemoteNodeInputSchema.parse({ ...HOST_ONLY_ADDRESS, label: '  devbox  ' }).label).toBe('devbox')
  })

  it('WHEN the label is at the limit of 64 characters THEN the add input is accepted', () => {
    const label: string = 'a'.repeat(NODE_LABEL_MAX_CHARS)

    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, label }).success).toBe(true)
  })

  it('WHEN a 64-character label has surrounding spaces THEN it is accepted, because the limit applies after trim', () => {
    const label: string = `  ${'a'.repeat(NODE_LABEL_MAX_CHARS)}  `

    expect(AddRemoteNodeInputSchema.parse({ ...HOST_ONLY_ADDRESS, label }).label).toBe('a'.repeat(NODE_LABEL_MAX_CHARS))
  })

  it.each([
    { description: 'the label is empty', label: '' },
    { description: 'the label is only spaces', label: '   ' },
    { description: 'the trimmed label is 65 characters', label: 'a'.repeat(NODE_LABEL_MAX_CHARS + 1) }
  ])('WHEN $description THEN the add input is refused', ({ label }: { readonly label: string }) => {
    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, label }).success).toBe(false)
  })

  it.each([
    { description: 'the host starts with a dash (option injection)', sshHost: '-oProxyCommand=x' },
    { description: 'the host contains a user part', sshHost: 'sid@devbox' },
    { description: 'the host contains a space', sshHost: 'dev box' },
    { description: 'the host is empty', sshHost: '' },
    { description: 'the host is 254 characters', sshHost: 'a'.repeat(254) }
  ])('WHEN $description THEN the add input is refused', ({ sshHost }: { readonly sshHost: string }) => {
    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, sshHost }).success).toBe(false)
  })

  it.each([
    { description: 'the port is 0', sshPort: 0 },
    { description: 'the port is 65536', sshPort: 65_536 },
    { description: 'the port is fractional', sshPort: 22.5 }
  ])('WHEN $description THEN the add input is refused', ({ sshPort }: { readonly sshPort: number }) => {
    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, sshPort }).success).toBe(false)
  })

  it.each([
    { description: 'the user starts with a dash', sshUser: '-l' },
    { description: 'the user contains a space', sshUser: 'a b' }
  ])('WHEN $description THEN the add input is refused', ({ sshUser }: { readonly sshUser: string }) => {
    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, sshUser }).success).toBe(false)
  })

  it.each([
    { description: 'the identity file is relative', identityFile: 'id_rsa' },
    { description: 'the identity file contains a line feed', identityFile: '~/.ssh/id\nx' }
  ])('WHEN $description THEN the add input is refused', ({ identityFile }: { readonly identityFile: string }) => {
    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, identityFile }).success).toBe(false)
  })

  it.each([
    { description: 'the slo path has a shell separator and a second word', sloPath: 'slo; rm -rf ~' },
    { description: 'the slo path has a command substitution', sloPath: '$(id)' },
    { description: 'the slo path has a backtick substitution', sloPath: '`id`' },
    { description: 'the slo path has a space', sloPath: 'slo desktop-helper' },
    { description: 'the slo path starts with a dash', sloPath: '-x' },
    { description: 'the slo path has a pipe', sloPath: 'a|b' },
    { description: 'the slo path names another user home', sloPath: '~user/slo' }
  ])('WHEN $description THEN the add input is refused', ({ sloPath }: { readonly sloPath: string }) => {
    expect(AddRemoteNodeInputSchema.safeParse({ ...HOST_ONLY_ADDRESS, sloPath }).success).toBe(false)
  })
})

describe('NodeIdSchema', () => {
  it('WHEN the id is local THEN it is accepted', () => {
    expect(NodeIdSchema.safeParse('local').success).toBe(true)
  })

  it('WHEN the id is a UUID THEN it is accepted', () => {
    expect(NodeIdSchema.safeParse(REMOTE_NODE_ID).success).toBe(true)
  })

  it('WHEN the id is the word remote THEN it is refused', () => {
    expect(NodeIdSchema.safeParse('remote').success).toBe(false)
  })
})

describe('RemoteNodeReferenceInputSchema', () => {
  it('WHEN the reference names a remote UUID THEN it is accepted', () => {
    expect(RemoteNodeReferenceInputSchema.safeParse({ nodeId: REMOTE_NODE_ID }).success).toBe(true)
  })

  it('WHEN the reference names the local node THEN it is refused, because connect, disconnect and remove are remote-only', () => {
    expect(RemoteNodeReferenceInputSchema.safeParse({ nodeId: 'local' }).success).toBe(false)
  })
})

describe('SessionRefSchema', () => {
  it('WHEN the reference names the local node and a session THEN it is accepted', () => {
    expect(SessionRefSchema.safeParse({ nodeId: 'local', sessionId: SESSION_ID }).success).toBe(true)
  })

  it('WHEN the reference has a node id that is neither local nor a UUID THEN it is refused', () => {
    expect(SessionRefSchema.safeParse({ nodeId: 'remote', sessionId: SESSION_ID }).success).toBe(false)
  })
})

/** 113.a.2.9 §6: every input that names a session gets an optional nodeId; absent means the local node. */
const SESSION_INPUT_CASES: readonly { readonly name: string; readonly schema: ZodTypeAny; readonly input: Record<string, unknown> }[] = [
  {
    name: 'ReadSessionHistoryInputSchema',
    schema: ReadSessionHistoryInputSchema,
    input: { sessionId: SESSION_ID, afterSequence: 0 }
  },
  {
    name: 'SendPromptInputSchema',
    schema: SendPromptInputSchema,
    input: { sessionId: SESSION_ID, clientMessageId: CLIENT_MESSAGE_ID, text: 'hello' }
  },
  {
    name: 'GetPromptReceiptInputSchema',
    schema: GetPromptReceiptInputSchema,
    input: { clientMessageId: CLIENT_MESSAGE_ID }
  },
  {
    name: 'RequestSessionSettingsInputSchema',
    schema: RequestSessionSettingsInputSchema,
    input: { sessionId: SESSION_ID, clientRequestId: CLIENT_REQUEST_ID, modelName: 'gpt-5.5' }
  },
  {
    name: 'GetSettingsReceiptInputSchema',
    schema: GetSettingsReceiptInputSchema,
    input: { clientRequestId: CLIENT_REQUEST_ID }
  },
  {
    name: 'SessionReferenceInputSchema',
    schema: SessionReferenceInputSchema,
    input: { sessionId: SESSION_ID }
  }
]

describe.each(SESSION_INPUT_CASES)('$name optional nodeId', ({ schema, input }) => {
  it('WHEN no nodeId is sent THEN the input still parses without one (no regression for existing callers)', () => {
    expect(schema.safeParse(input).success).toBe(true)
  })

  it('WHEN nodeId is local THEN the input parses and keeps the node id', () => {
    expect(schema.parse({ ...input, nodeId: 'local' })).toMatchObject({ nodeId: 'local' })
  })

  it('WHEN nodeId is a remote UUID THEN the input parses and keeps the node id', () => {
    expect(schema.parse({ ...input, nodeId: REMOTE_NODE_ID })).toMatchObject({ nodeId: REMOTE_NODE_ID })
  })

  it('WHEN nodeId is neither local nor a UUID THEN the input is refused', () => {
    expect(schema.safeParse({ ...input, nodeId: 'x' }).success).toBe(false)
  })
})

describe('RequestSessionSettingsInputSchema node refine', () => {
  it('WHEN a settings request names a node and changes nothing THEN it is still refused', () => {
    expect(
      RequestSessionSettingsInputSchema.safeParse({ sessionId: SESSION_ID, clientRequestId: CLIENT_REQUEST_ID, nodeId: 'local' }).success
    ).toBe(false)
  })
})

describe('SidebarSessionSchema nodeId', () => {
  const SIDEBAR_ROW = {
    sessionId: SESSION_ID,
    label: 'Fix desktop tables',
    topicName: null,
    shortId: '7c2d9e41',
    projectPath: '/work/slo',
    projectName: 'slo',
    updatedAt: '2026-11-28T10:00:00Z',
    availability: 'live',
    activity: 'working',
    ownerKind: 'tui',
    parentSessionId: null,
    sessionRole: 'primary',
    hidden: false,
    hostedByThisDesktop: false
  }

  it('WHEN a sidebar row has no nodeId THEN the schema refuses it', () => {
    expect(SidebarSessionSchema.safeParse(SIDEBAR_ROW).success).toBe(false)
  })

  it('WHEN a sidebar row names the local node THEN the schema accepts it and keeps the node id', () => {
    expect(SidebarSessionSchema.parse({ ...SIDEBAR_ROW, nodeId: 'local' })).toMatchObject({ nodeId: 'local' })
  })
})

describe('NodeViewSchema', () => {
  it('WHEN the local node is connected THEN its view is accepted with a null target and failure', () => {
    const localView = {
      nodeId: 'local',
      kind: 'local',
      label: 'Local',
      target: null,
      state: 'connected',
      failure: null,
      nextAttemptAt: null,
      sessionsReadAt: '2026-11-28T10:00:00Z'
    }

    expect(NodeViewSchema.safeParse(localView).success).toBe(true)
  })

  it('WHEN a remote node failed THEN its view carries the failure kind, message, detail and retry flag', () => {
    const failedView = {
      nodeId: REMOTE_NODE_ID,
      kind: 'ssh',
      label: 'gpu-box',
      target: 'sid@gpu-box:2222',
      state: 'failed',
      failure: {
        kind: 'auth_failed',
        message: 'SSH refused the login.',
        detail: 'Permission denied (publickey).',
        willRetry: false
      },
      nextAttemptAt: null,
      sessionsReadAt: null
    }

    expect(NodeViewSchema.parse(failedView)).toMatchObject({ failure: { kind: 'auth_failed', willRetry: false } })
  })

  it('WHEN the state is a word outside the four connection states THEN the view is refused', () => {
    const view = {
      nodeId: 'local',
      kind: 'local',
      label: 'Local',
      target: null,
      state: 'offline',
      failure: null,
      nextAttemptAt: null,
      sessionsReadAt: null
    }

    expect(NodeViewSchema.safeParse(view).success).toBe(false)
  })
})

describe('node error codes and IPC channels', () => {
  it('WHEN the renderer checks the node error codes THEN all five are known', () => {
    for (const code of ['node_not_found', 'node_not_connected', 'node_already_added', 'node_limit_reached', 'node_action_unsupported']) {
      expect(DesktopErrorCodeSchema.safeParse(code).success).toBe(true)
    }
  })

  it('WHEN the bridge names its node channels THEN they use the fixed wire names', () => {
    expect(IpcChannel).toMatchObject({
      listNodes: 'slo:nodes:list',
      addRemoteNode: 'slo:nodes:add',
      removeRemoteNode: 'slo:nodes:remove',
      connectRemoteNode: 'slo:nodes:connect',
      disconnectRemoteNode: 'slo:nodes:disconnect',
      nodeStatus: 'slo:nodes:status'
    })
  })
})
