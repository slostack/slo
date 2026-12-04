// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatActionRegistry, type ChatActionContext } from '../src/renderer/src/chat/chatActionRegistry'

/** 114 §3.5: one registry replaces the click `if` chain. */

function clickOn({ element }: { readonly element: Element }): MouseEvent {
  const event: MouseEvent = new MouseEvent('click', { bubbles: true })
  Object.defineProperty(event, 'target', { value: element })
  return event
}

function buildTree({ html }: { readonly html: string }): HTMLElement {
  const root: HTMLDivElement = document.createElement('div')
  root.innerHTML = html
  return root
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('ChatActionRegistry (114 §3.5)', () => {
  it('runs the handler of the nearest data-action from the click target', () => {
    const registry: ChatActionRegistry = new ChatActionRegistry()
    const triggers: string[] = []
    registry.register({ action: 'outer', handler: (): void => void triggers.push('outer') })
    registry.register({ action: 'inner', handler: ({ trigger }: ChatActionContext): void => void triggers.push(trigger.dataset.action ?? '') })
    const root: HTMLElement = buildTree({ html: '<div data-action="outer"><button data-action="inner"><span>label</span></button></div>' })

    const didRun: boolean = registry.dispatch({ event: clickOn({ element: root.querySelector('span')! }) })

    expect(didRun).toBe(true)
    expect(triggers).toEqual(['inner'])
  })

  it('returns false when the action has no handler', () => {
    const registry: ChatActionRegistry = new ChatActionRegistry()
    const root: HTMLElement = buildTree({ html: '<button data-action="unknown">x</button>' })

    expect(registry.dispatch({ event: clickOn({ element: root.querySelector('button')! }) })).toBe(false)
  })

  it('returns false when no element up the tree carries data-action', () => {
    const registry: ChatActionRegistry = new ChatActionRegistry()
    const root: HTMLElement = buildTree({ html: '<p><b>text</b></p>' })

    expect(registry.dispatch({ event: clickOn({ element: root.querySelector('b')! }) })).toBe(false)
  })

  it('throws when the same action is registered twice', () => {
    const registry: ChatActionRegistry = new ChatActionRegistry()
    registry.register({ action: 'copy', handler: (): void => undefined })

    expect(() => registry.register({ action: 'copy', handler: (): void => undefined })).toThrow('copy')
  })

  it('reports a throwing handler with the action name only', () => {
    const error = vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const registry: ChatActionRegistry = new ChatActionRegistry()
    registry.register({
      action: 'broken',
      handler: (): void => {
        throw new Error('secret code text')
      }
    })
    const root: HTMLElement = buildTree({ html: '<button data-action="broken">x</button>' })

    expect(registry.dispatch({ event: clickOn({ element: root.querySelector('button')! }) })).toBe(true)
    expect(error).toHaveBeenCalledWith('[slo-desktop] chat action failed', { action: 'broken' })
  })

  it('reports a rejecting handler with the action name only', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation((): void => undefined)
    const registry: ChatActionRegistry = new ChatActionRegistry()
    registry.register({ action: 'late', handler: (): Promise<void> => Promise.reject(new Error('later')) })
    const root: HTMLElement = buildTree({ html: '<button data-action="late">x</button>' })

    registry.dispatch({ event: clickOn({ element: root.querySelector('button')! }) })
    await new Promise<void>((resolve: () => void): void => void setTimeout(resolve, 0))

    expect(error).toHaveBeenCalledWith('[slo-desktop] chat action failed', { action: 'late' })
  })
})
