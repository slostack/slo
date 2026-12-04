import { describe, expect, it } from 'vitest'
import { WINDOW_COMMANDS, interpretCommandLine, type CommandLineInterpretation } from '../src/renderer/src/chat/windowCommands'

/** 113.a.2.6 §6.1 and A9: which composer lines the window runs itself. */

function interpret(text: string): CommandLineInterpretation {
  return interpretCommandLine({ text })
}

describe('interpretCommandLine (113.a.2.6 §6.1)', () => {
  it('treats text without a leading slash as a plain prompt', () => {
    expect(interpret('hello /clear')).toEqual({ kind: 'prompt' })
    expect(interpret(' /clear')).toEqual({ kind: 'prompt' })
  })

  it.each([
    ['/clear', { kind: 'clear-chat' }],
    ['/new', { kind: 'new-session' }],
    ['/exit', { kind: 'stop-session' }],
    ['/quit', { kind: 'stop-session' }],
    ['/q', { kind: 'stop-session' }]
  ])('runs %s in the window', (line: string, action: unknown) => {
    expect(interpret(line)).toEqual({ kind: 'window-command', action })
  })

  it('answers /theme with a local notice', () => {
    expect(interpret('/theme')).toEqual({
      kind: 'window-command',
      action: { kind: 'notice', message: 'The desktop follows the system theme.' }
    })
  })

  /** 113.a.2.8 A1: `/auth` opens the provider dialog. It no longer points at `slo auth`, which does not exist. */
  it('runs /auth in the window by opening the provider dialog', () => {
    expect(interpret('/auth')).toEqual({ kind: 'window-command', action: { kind: 'open-authentication' } })
  })

  it('ignores trailing arguments and surrounding case when naming the command', () => {
    expect(interpret('/clear now')).toEqual({ kind: 'window-command', action: { kind: 'clear-chat' } })
    expect(interpret('/CLEAR')).toEqual({ kind: 'window-command', action: { kind: 'clear-chat' } })
  })

  it('sends every other slash line to the session', () => {
    expect(interpret('/compact')).toEqual({ kind: 'session-command' })
    expect(interpret('/queue cancel 2')).toEqual({ kind: 'session-command' })
    expect(interpret('/nope')).toEqual({ kind: 'session-command' })
    expect(interpret('/')).toEqual({ kind: 'session-command' })
    expect(interpret('/ clear')).toEqual({ kind: 'session-command' })
    expect(interpret('/clearish')).toEqual({ kind: 'session-command' })
  })

  it('declares exactly the window commands of the spec', () => {
    expect(Object.keys(WINDOW_COMMANDS).sort()).toEqual(['auth', 'clear', 'code', 'exit', 'new', 'q', 'quit', 'theme'])
  })
})
