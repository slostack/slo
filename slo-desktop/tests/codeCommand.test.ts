import { describe, expect, it } from 'vitest'
import { interpretCommandLine, parseCodeArgument } from '../src/renderer/src/chat/windowCommands'

/** 114.a.4 §6.5.5: `/code path[:line]` is a window command that opens the editor. */

const USAGE: string = 'Usage: /code <path>[:line] (quote paths containing spaces).'

describe('parseCodeArgument', () => {
  it.each([
    ['src/app.ts', { path: 'src/app.ts', mode: 'file' }],
    ['src/app.ts:44', { path: 'src/app.ts', line: 44, mode: 'file' }],
    ['src/app.ts:44:3', { path: 'src/app.ts', line: 44, mode: 'file' }],
    ['"my file.ts":12', { path: 'my file.ts', line: 12, mode: 'file' }],
    ["'my file.ts'", { path: 'my file.ts', mode: 'file' }],
    ['a:b.ts', { path: 'a:b.ts', mode: 'file' }],
    ['src/app.ts:0', { path: 'src/app.ts', mode: 'file' }],
    ['/work/slo/src/app.ts:7', { path: '/work/slo/src/app.ts', line: 7, mode: 'file' }]
  ])('reads %s', (argument: string, request: unknown) => {
    expect(parseCodeArgument({ argument })).toEqual({ kind: 'open-editor', request })
  })

  it.each(['', '   ', 'my file.ts', '"unclosed', ':12'])('answers %j with the usage notice', (argument: string) => {
    expect(parseCodeArgument({ argument })).toEqual({ kind: 'notice', message: USAGE })
  })
})

describe('interpretCommandLine for /code', () => {
  it('runs /code in the window with its argument, so it never reaches the session', () => {
    expect(interpretCommandLine({ text: '/code src/auth/session.ts:44' })).toEqual({
      kind: 'window-command',
      action: { kind: 'open-editor', request: { path: 'src/auth/session.ts', line: 44, mode: 'file' } }
    })
  })

  it('answers a bare /code with the usage notice', () => {
    expect(interpretCommandLine({ text: '/code' })).toEqual({ kind: 'window-command', action: { kind: 'notice', message: USAGE } })
  })
})
