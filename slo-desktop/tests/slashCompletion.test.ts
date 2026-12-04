// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import type { SlashCommand } from '../src/shared/contract'
import {
  buildArgumentCompletion,
  buildCommandCompletion,
  findSlashCommand,
  parseSlashDraft
} from '../src/renderer/src/chat/slashCommands/slashCompletion'
import { SCRIPTED_SLASH_COMMANDS } from './fixtures/scriptedDesktopBridge'

/** 114.b.P §5.2: what the autocomplete offers for a draft. Pure rules, so they are tested alone. */

const COMMANDS: readonly SlashCommand[] = SCRIPTED_SLASH_COMMANDS

function commandNamed({ name }: { readonly name: string }): SlashCommand {
  const command: SlashCommand | null = findSlashCommand({ token: name, commands: COMMANDS })
  if (command === null) throw new Error(`No scripted command ${name}`)
  return command
}

describe('parseSlashDraft', () => {
  it.each([
    ['hello /tree', { kind: 'none' }],
    ['', { kind: 'none' }],
    ['/tr\nmore', { kind: 'none' }],
    ['/', { kind: 'command', query: '' }],
    ['/Tr', { kind: 'command', query: 'Tr' }],
    ['/tree ', { kind: 'argument', commandToken: 'tree', query: '' }],
    ['/tree  ma', { kind: 'argument', commandToken: 'tree', query: 'ma' }],
    ['/tui show more', { kind: 'argument', commandToken: 'tui', query: 'show more' }]
  ])('reads %j', (draft, expected) => {
    expect(parseSlashDraft({ draft })).toEqual(expected)
  })
})

describe('findSlashCommand', () => {
  it('finds a command by name or alias, ignoring case', () => {
    expect(findSlashCommand({ token: 'TREE', commands: COMMANDS })?.name).toBe('tree')
    expect(findSlashCommand({ token: 'q', commands: COMMANDS })?.name).toBe('exit')
    expect(findSlashCommand({ token: 'nope', commands: COMMANDS })).toBeNull()
  })
})

describe('buildCommandCompletion', () => {
  it('lists every command for a bare slash, in registry order', () => {
    const completion = buildCommandCompletion({ draft: '/', query: '', commands: COMMANDS })

    expect(completion.rows.map((row) => row.label)).toEqual(COMMANDS.map((command) => `/${command.name}`))
    expect(completion.isDraftComplete).toBe(false)
  })

  it('matches names and aliases by prefix, exact matches first', () => {
    const completion = buildCommandCompletion({ draft: '/c', query: 'c', commands: COMMANDS })

    expect(completion.rows.map((row) => row.label)).toEqual(['/clear', '/code', '/compact'])
    expect(buildCommandCompletion({ draft: '/q', query: 'q', commands: COMMANDS }).rows[0]).toEqual({
      label: '/exit',
      detail: 'quit the TUI (/quit, /q)',
      replacement: '/exit'
    })
  })

  it('ends a command that takes an argument with a space, so its choices follow', () => {
    const completion = buildCommandCompletion({ draft: '/tr', query: 'tr', commands: COMMANDS })

    expect(completion.rows).toEqual([{ label: '/tree', detail: 'show session history as a tree', replacement: '/tree ' }])
  })

  it('drops the row the draft already is, and calls the draft complete when it names a command', () => {
    expect(buildCommandCompletion({ draft: '/compact', query: 'compact', commands: COMMANDS })).toEqual({ rows: [], isDraftComplete: true })

    const tree = buildCommandCompletion({ draft: '/tree', query: 'tree', commands: COMMANDS })
    expect(tree.rows.map((row) => row.replacement)).toEqual(['/tree '])
    expect(tree.isDraftComplete).toBe(true)
  })
})

describe('buildArgumentCompletion', () => {
  const tree: SlashCommand = commandNamed({ name: 'tree' })

  it('lists the choices that start with the typed text', () => {
    const completion = buildArgumentCompletion({ draft: '/tree M', command: tree, query: 'M', choices: tree.argumentChoices })

    expect(completion).toEqual({ rows: [{ label: 'markdown', detail: '/tree', replacement: '/tree markdown' }], isDraftComplete: false })
  })

  it('writes the canonical name when the draft used an alias', () => {
    const exit: SlashCommand = commandNamed({ name: 'exit' })

    const completion = buildArgumentCompletion({ draft: '/q n', command: exit, query: 'n', choices: ['now'] })

    expect(completion.rows[0].replacement).toBe('/exit now')
  })

  it('calls an empty argument complete, so Enter still sends the bare command', () => {
    const completion = buildArgumentCompletion({ draft: '/tree ', command: tree, query: '', choices: tree.argumentChoices })

    expect(completion.rows.map((row) => row.label)).toEqual(['textual', 'markdown', 'html'])
    expect(completion.isDraftComplete).toBe(true)
  })

  it('shows nothing once the draft is a whole choice', () => {
    expect(buildArgumentCompletion({ draft: '/tree html', command: tree, query: 'html', choices: tree.argumentChoices })).toEqual({
      rows: [],
      isDraftComplete: true
    })
  })
})
