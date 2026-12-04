// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Composer, type ComposerSubmission } from '../src/renderer/src/chat/composer'
import type { SettingsChipName } from '../src/renderer/src/chat/settingsChips'
import { SlashCommandSource } from '../src/renderer/src/chat/slashCommands/slashCommandSource'
import { DesktopBridgeError, LOCAL_NODE_ID, type SlashCommand } from '../src/shared/contract'
import { SCRIPTED_SLASH_COMMANDS } from './fixtures/scriptedDesktopBridge'

/**
 * 114.b.P §5.2 and §5.3: the composer offers the node's slash commands while a slash line is typed, and the
 * `/` button lists every command with a picker for its arguments. The list comes from a real
 * `SlashCommandSource`; only its bridge call is scripted.
 */

const AVAILABLE: { readonly enabled: true; readonly reason: null } = { enabled: true, reason: null }

interface MountedSlashComposer {
  readonly root: HTMLElement
  readonly composer: Composer
  readonly textarea: HTMLTextAreaElement
  readonly submitted: string[]
  readonly openedPickers: SettingsChipName[]
}

afterEach((): void => {
  document.body.replaceChildren()
})

function mountSlashComposer({
  listCommands = async (): Promise<SlashCommand[]> => [...SCRIPTED_SLASH_COMMANDS],
  isPickerOpenable = true
}: { readonly listCommands?: () => Promise<SlashCommand[]>; readonly isPickerOpenable?: boolean } = {}): MountedSlashComposer {
  const root: HTMLDivElement = document.createElement('div')
  document.body.append(root)
  const submitted: string[] = []
  const openedPickers: SettingsChipName[] = []
  const composer: Composer = new Composer({
    root,
    onSubmit: async ({ text }: ComposerSubmission): Promise<void> => void submitted.push(text),
    slashCommands: {
      source: new SlashCommandSource({
        listCommands,
        nodeIdOf: () => LOCAL_NODE_ID,
        sessionArgumentChoices: { model: async (): Promise<string[]> => ['claude-opus-5-5', 'gpt-5.5'] }
      }),
      openSettingsPicker: ({ picker }: { readonly picker: SettingsChipName }): boolean => {
        openedPickers.push(picker)
        return isPickerOpenable
      }
    }
  })
  composer.update(AVAILABLE)
  const textarea: HTMLTextAreaElement | null = root.querySelector('textarea')
  if (textarea === null) throw new Error('The composer has no textarea')
  return { root, composer, textarea, submitted, openedPickers }
}

function typeDraft({ textarea, text }: { readonly textarea: HTMLTextAreaElement; readonly text: string }): void {
  textarea.value = text
  textarea.dispatchEvent(new Event('input', { bubbles: true }))
}

function pressKey({ textarea, key }: { readonly textarea: HTMLTextAreaElement; readonly key: string }): KeyboardEvent {
  const event: KeyboardEvent = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true })
  textarea.dispatchEvent(event)
  return event
}

function popupLabels({ root }: { readonly root: HTMLElement }): string[] {
  return [...root.querySelectorAll('.slash-popup [role="option"] .slash-popup__label')].map((label: Element): string => label.textContent ?? '')
}

function highlightedLabel({ root }: { readonly root: HTMLElement }): string | null {
  return root.querySelector('.slash-popup [aria-selected="true"] .slash-popup__label')?.textContent ?? null
}

function openCommandMenu({ root }: { readonly root: HTMLElement }): void {
  const button: HTMLButtonElement | null = root.querySelector('.command-menu__button')
  if (button === null) throw new Error('The composer has no command menu button')
  button.click()
}

function menuItem({ root, selector }: { readonly root: HTMLElement; readonly selector: string }): HTMLButtonElement {
  const item: HTMLButtonElement | null = root.querySelector(`.command-menu ${selector}`)
  if (item === null) throw new Error(`The command menu has no ${selector}`)
  return item
}

describe('Composer slash autocomplete (114.b.P §5.2)', () => {
  it('lists every command for a bare slash, and narrows by prefix', async () => {
    const { root, textarea } = mountSlashComposer()

    typeDraft({ textarea, text: '/' })
    await vi.waitFor(() => expect(popupLabels({ root })).toHaveLength(SCRIPTED_SLASH_COMMANDS.length))
    typeDraft({ textarea, text: '/c' })

    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['/clear', '/code', '/compact']))
    expect(textarea.getAttribute('aria-expanded')).toBe('true')
  })

  it('moves the highlight with the arrow keys and accepts with Tab', async () => {
    const { root, textarea, submitted } = mountSlashComposer()
    typeDraft({ textarea, text: '/c' })
    await vi.waitFor(() => expect(highlightedLabel({ root })).toBe('/clear'))

    expect(pressKey({ textarea, key: 'ArrowDown' }).defaultPrevented).toBe(true)
    expect(highlightedLabel({ root })).toBe('/code')
    pressKey({ textarea, key: 'Tab' })

    expect(textarea.value).toBe('/code ')
    expect(submitted).toEqual([])
  })

  it('completes a command, then its argument, then sends the whole line with Enter', async () => {
    const { root, textarea, submitted } = mountSlashComposer()

    typeDraft({ textarea, text: '/tr' })
    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['/tree']))
    pressKey({ textarea, key: 'Enter' })
    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['textual', 'markdown', 'html']))
    typeDraft({ textarea, text: '/tree m' })
    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['markdown']))
    pressKey({ textarea, key: 'Enter' })
    await vi.waitFor(() => expect(root.querySelector('.slash-popup')?.hasAttribute('hidden')).toBe(true))
    pressKey({ textarea, key: 'Enter' })

    expect(submitted).toEqual(['/tree markdown'])
  })

  it('sends a complete command on Enter instead of accepting a row', async () => {
    const { root, textarea, submitted } = mountSlashComposer()

    typeDraft({ textarea, text: '/tree' })
    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['/tree']))
    pressKey({ textarea, key: 'Enter' })

    expect(submitted).toEqual(['/tree'])
  })

  it('accepts the row the user moved to even when the draft was complete', async () => {
    const { root, textarea, submitted } = mountSlashComposer()
    typeDraft({ textarea, text: '/tree ' })
    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['textual', 'markdown', 'html']))

    pressKey({ textarea, key: 'ArrowDown' })
    pressKey({ textarea, key: 'Enter' })

    expect(textarea.value).toBe('/tree markdown')
    expect(submitted).toEqual([])
  })

  it('offers the session choices after the registry choices for /model', async () => {
    const { root, textarea } = mountSlashComposer()

    typeDraft({ textarea, text: '/model ' })

    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['refresh', 'claude-opus-5-5', 'gpt-5.5']))
  })

  it('closes on Escape until the draft changes, and Enter then sends', async () => {
    const { root, textarea, submitted } = mountSlashComposer()
    typeDraft({ textarea, text: '/c' })
    await vi.waitFor(() => expect(popupLabels({ root })).toHaveLength(3))

    expect(pressKey({ textarea, key: 'Escape' }).defaultPrevented).toBe(true)
    expect(root.querySelector('.slash-popup')?.hasAttribute('hidden')).toBe(true)
    pressKey({ textarea, key: 'Enter' })

    expect(submitted).toEqual(['/c'])
  })

  it('accepts a row on click', async () => {
    const { root, textarea } = mountSlashComposer()
    typeDraft({ textarea, text: '/re' })
    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['/reasoning', '/rename']))

    root.querySelectorAll<HTMLElement>('.slash-popup [role="option"]')[1].click()

    expect(textarea.value).toBe('/rename ')
  })

  it('offers nothing for prose, and nothing when the list cannot load', async () => {
    const failing = mountSlashComposer({
      listCommands: async (): Promise<SlashCommand[]> => {
        throw new DesktopBridgeError({ code: 'unknown_operation', message: 'This helper does not serve that operation.' })
      }
    })
    typeDraft({ textarea: failing.textarea, text: '/c' })
    const prose = mountSlashComposer()
    typeDraft({ textarea: prose.textarea, text: 'hello /c' })
    await new Promise<void>((settle: () => void): void => void setTimeout(settle, 10))

    expect(popupLabels({ root: failing.root })).toEqual([])
    expect(popupLabels({ root: prose.root })).toEqual([])
  })

  it('loads the list once for many drafts', async () => {
    const listCommands = vi.fn(async (): Promise<SlashCommand[]> => [...SCRIPTED_SLASH_COMMANDS])
    const { root, textarea } = mountSlashComposer({ listCommands })

    typeDraft({ textarea, text: '/' })
    typeDraft({ textarea, text: '/t' })
    await vi.waitFor(() => expect(popupLabels({ root })).toEqual(['/tree']))

    expect(listCommands).toHaveBeenCalledTimes(1)
  })
})

describe('Composer command menu (114.b.P §5.3)', () => {
  it('lists every command with its description and filters them', async () => {
    const { root } = mountSlashComposer()

    openCommandMenu({ root })
    await vi.waitFor(() => expect(root.querySelectorAll('.command-menu [data-command]')).toHaveLength(SCRIPTED_SLASH_COMMANDS.length))
    const filter: HTMLInputElement | null = root.querySelector('.command-menu__filter')
    if (filter === null) throw new Error('The command menu has no filter')
    filter.value = 'tree'
    filter.dispatchEvent(new Event('input'))

    expect([...root.querySelectorAll('.command-menu [data-command]')].map((item: Element): string | null => item.getAttribute('data-command'))).toEqual(['tree'])
  })

  it('sends a command without an argument at once and keeps the draft', async () => {
    const { root, textarea, submitted } = mountSlashComposer()
    typeDraft({ textarea, text: 'half-written thought' })

    openCommandMenu({ root })
    await vi.waitFor(() => menuItem({ root, selector: '[data-command="compact"]' }).click())

    await vi.waitFor(() => expect(submitted).toEqual(['/compact']))
    expect(textarea.value).toBe('half-written thought')
    expect(root.querySelector('.command-menu')).toBeNull()
  })

  it('offers the bare command and each choice for a command with choices', async () => {
    const { root, submitted } = mountSlashComposer()

    openCommandMenu({ root })
    await vi.waitFor(() => menuItem({ root, selector: '[data-command="tree"]' }).click())
    expect([...root.querySelectorAll('.command-menu [data-argument]')].map((item: Element): string | null => item.getAttribute('data-argument'))).toEqual([
      '',
      'textual',
      'markdown',
      'html'
    ])
    menuItem({ root, selector: '[data-argument="markdown"]' }).click()

    await vi.waitFor(() => expect(submitted).toEqual(['/tree markdown']))
  })

  it('puts a free-text command in the composer for its argument', async () => {
    const { root, textarea, submitted } = mountSlashComposer()

    openCommandMenu({ root })
    await vi.waitFor(() => menuItem({ root, selector: '[data-command="rename"]' }).click())

    expect(textarea.value).toBe('/rename ')
    expect(document.activeElement).toBe(textarea)
    expect(submitted).toEqual([])
  })

  it.each([['model'], ['reasoning']])('opens the %s picker for /%s', async (name) => {
    const { root, submitted, openedPickers } = mountSlashComposer()

    openCommandMenu({ root })
    await vi.waitFor(() => menuItem({ root, selector: `[data-command="${name}"]` }).click())

    expect(openedPickers).toEqual([name])
    expect(submitted).toEqual([])
  })

  it('drafts the command when its picker cannot open, as in a stopped session', async () => {
    const { root, textarea } = mountSlashComposer({ isPickerOpenable: false })

    openCommandMenu({ root })
    await vi.waitFor(() => menuItem({ root, selector: '[data-command="reasoning"]' }).click())

    expect(textarea.value).toBe('/reasoning ')
  })

  it('says why when the list cannot load, and retries on the next open', async () => {
    let shouldFail: boolean = true
    const { root } = mountSlashComposer({
      listCommands: async (): Promise<SlashCommand[]> => {
        if (shouldFail) throw new DesktopBridgeError({ code: 'unknown_operation', message: 'This helper does not serve that operation.' })
        return [...SCRIPTED_SLASH_COMMANDS]
      }
    })

    openCommandMenu({ root })
    await vi.waitFor(() =>
      expect(root.querySelector('.command-menu__note')?.textContent).toBe('Could not load commands: This helper does not serve that operation.')
    )
    openCommandMenu({ root })
    shouldFail = false
    openCommandMenu({ root })

    await vi.waitFor(() => expect(root.querySelectorAll('.command-menu [data-command]')).toHaveLength(SCRIPTED_SLASH_COMMANDS.length))
  })

  it('is disabled while the composer is', () => {
    const { root, composer } = mountSlashComposer()

    composer.update({ enabled: false, reason: 'Session stopped' })

    expect(root.querySelector<HTMLButtonElement>('.command-menu__button')?.disabled).toBe(true)
  })
})
