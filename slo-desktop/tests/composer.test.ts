// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Composer, type ComposerSubmission } from '../src/renderer/src/chat/composer'
import { PROMPT_TEXT_MAX_CHARS } from '../src/shared/contract'

/** 113.a.2.2 §5.6 and §8 A9: the composer owns the draft, the submit keys and the send guard. */

const UUID_PATTERN: RegExp = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
const AVAILABLE: { readonly enabled: true; readonly reason: null } = { enabled: true, reason: null }

interface MountedComposer {
  readonly composer: Composer
  readonly textarea: HTMLTextAreaElement
  readonly sendButton: HTMLButtonElement
  readonly reasonElement: HTMLElement
}

afterEach((): void => {
  document.body.replaceChildren()
})

function mountComposer({ onSubmit }: { readonly onSubmit: (submission: ComposerSubmission) => Promise<void> }): MountedComposer {
  const root: HTMLDivElement = document.createElement('div')
  document.body.append(root)
  const composer: Composer = new Composer({ root, onSubmit })
  composer.update(AVAILABLE)
  return {
    composer,
    textarea: queryRequired<HTMLTextAreaElement>({ root, selector: 'textarea' }),
    sendButton: queryRequired<HTMLButtonElement>({ root, selector: 'button[type="submit"]' }),
    reasonElement: queryRequired<HTMLElement>({ root, selector: '.composer-foot__reason' })
  }
}

function queryRequired<TElement extends Element>({
  root,
  selector
}: {
  readonly root: ParentNode
  readonly selector: string
}): TElement {
  const element: TElement | null = root.querySelector<TElement>(selector)
  if (element === null) throw new Error(`Missing ${selector} in the composer`)
  return element
}

/** Types a draft the way the browser does: the value changes, then an `input` event fires. */
function typeDraft({ textarea, text }: { readonly textarea: HTMLTextAreaElement; readonly text: string }): void {
  textarea.value = text
  textarea.dispatchEvent(new Event('input', { bubbles: true }))
}

function pressEnter({
  textarea,
  shiftKey = false,
  isComposing = false,
  keyCode
}: {
  readonly textarea: HTMLTextAreaElement
  readonly shiftKey?: boolean
  readonly isComposing?: boolean
  readonly keyCode?: number
}): KeyboardEvent {
  const event: KeyboardEvent = new KeyboardEvent('keydown', {
    key: 'Enter',
    shiftKey,
    isComposing,
    bubbles: true,
    cancelable: true
  })
  if (keyCode !== undefined) Object.defineProperty(event, 'keyCode', { value: keyCode })
  textarea.dispatchEvent(event)
  return event
}

function deferredSubmission(): { readonly promise: Promise<void>; readonly resolve: () => void } {
  let resolve: () => void = (): void => undefined
  const promise: Promise<void> = new Promise<void>((settle: () => void): void => {
    resolve = settle
  })
  return { promise, resolve }
}

async function flushPendingWork(): Promise<void> {
  await new Promise<void>((settle: () => void): void => {
    setTimeout(settle, 0)
  })
}

describe('Composer submit keys (113.a.2.2 §5.6, A9)', () => {
  it('starts disabled until the caller reports availability', () => {
    const root: HTMLDivElement = document.createElement('div')
    document.body.append(root)
    new Composer({ root, onSubmit: vi.fn(async (): Promise<void> => undefined) })

    const sendButton: HTMLButtonElement = queryRequired<HTMLButtonElement>({ root, selector: 'button[type="submit"]' })
    const textarea: HTMLTextAreaElement = queryRequired<HTMLTextAreaElement>({ root, selector: 'textarea' })
    expect(textarea.disabled).toBe(true)
    expect(sendButton.disabled).toBe(true)
  })

  it('submits the trimmed draft on Enter with a UUID clientMessageId', () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea } = mountComposer({ onSubmit })

    typeDraft({ textarea, text: '  List the files here\n' })
    const enterEvent: KeyboardEvent = pressEnter({ textarea })

    expect(enterEvent.defaultPrevented).toBe(true)
    expect(onSubmit).toHaveBeenCalledTimes(1)
    const [submission]: [ComposerSubmission] = onSubmit.mock.calls[0]
    expect(submission.text).toBe('List the files here')
    expect(submission.clientMessageId).toMatch(UUID_PATTERN)
  })

  it('clears the draft when it is submitted', () => {
    const { textarea } = mountComposer({ onSubmit: vi.fn(async (): Promise<void> => undefined) })

    typeDraft({ textarea, text: 'Hello' })
    pressEnter({ textarea })

    expect(textarea.value).toBe('')
  })

  it('gives each submitted draft its own clientMessageId', async () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea } = mountComposer({ onSubmit })

    typeDraft({ textarea, text: 'First' })
    pressEnter({ textarea })
    await flushPendingWork()
    typeDraft({ textarea, text: 'Second' })
    pressEnter({ textarea })

    const [firstSubmission]: [ComposerSubmission] = onSubmit.mock.calls[0]
    const [secondSubmission]: [ComposerSubmission] = onSubmit.mock.calls[1]
    expect(firstSubmission.clientMessageId).not.toBe(secondSubmission.clientMessageId)
  })

  it('inserts a newline and does not submit on Shift+Enter', () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea } = mountComposer({ onSubmit })
    typeDraft({ textarea, text: 'Line one' })

    const enterEvent: KeyboardEvent = pressEnter({ textarea, shiftKey: true })

    expect(enterEvent.defaultPrevented).toBe(false)
    expect(onSubmit).not.toHaveBeenCalled()
    expect(textarea.value).toBe('Line one')
  })

  it.each([
    { label: 'IME composition flag', input: { isComposing: true } },
    { label: 'legacy keyCode 229', input: { keyCode: 229 } }
  ])('does not submit and leaves the key to the IME when $label is set', ({ input }) => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea } = mountComposer({ onSubmit })
    typeDraft({ textarea, text: 'はい' })

    const enterEvent: KeyboardEvent = pressEnter({ textarea, ...input })

    expect(enterEvent.defaultPrevented).toBe(false)
    expect(onSubmit).not.toHaveBeenCalled()
    expect(textarea.value).toBe('はい')
  })

  it('does not submit blank text and does not enable the send button for it', () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea, sendButton } = mountComposer({ onSubmit })

    typeDraft({ textarea, text: ' \n\t ' })
    pressEnter({ textarea })

    expect(onSubmit).not.toHaveBeenCalled()
    expect(sendButton.disabled).toBe(true)
  })

  it('submits a draft of exactly the prompt limit', () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea } = mountComposer({ onSubmit })
    typeDraft({ textarea, text: 'a'.repeat(PROMPT_TEXT_MAX_CHARS) })

    pressEnter({ textarea })

    expect(onSubmit).toHaveBeenCalledTimes(1)
  })

  it('does not submit a draft over the prompt limit and shows the reason', () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea, sendButton, reasonElement } = mountComposer({ onSubmit })

    typeDraft({ textarea, text: 'a'.repeat(PROMPT_TEXT_MAX_CHARS + 1) })
    pressEnter({ textarea })

    expect(onSubmit).not.toHaveBeenCalled()
    expect(sendButton.disabled).toBe(true)
    expect(reasonElement.textContent).toContain(`${PROMPT_TEXT_MAX_CHARS} characters`)
  })

  it('submits through the send button click', () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { textarea, sendButton } = mountComposer({ onSubmit })
    typeDraft({ textarea, text: 'Via the button' })

    sendButton.click()

    expect(onSubmit).toHaveBeenCalledTimes(1)
    expect(onSubmit.mock.calls[0][0].text).toBe('Via the button')
  })

  it('does not submit a second draft while the first submission is in flight', async () => {
    const firstSubmission: ReturnType<typeof deferredSubmission> = deferredSubmission()
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(() => firstSubmission.promise)
    const { textarea, sendButton } = mountComposer({ onSubmit })

    typeDraft({ textarea, text: 'first' })
    pressEnter({ textarea })
    typeDraft({ textarea, text: 'second' })
    pressEnter({ textarea })
    sendButton.click()

    expect(onSubmit).toHaveBeenCalledTimes(1)
    expect(sendButton.disabled).toBe(true)
    expect(textarea.value).toBe('second')

    firstSubmission.resolve()
    await flushPendingWork()
    pressEnter({ textarea })

    expect(onSubmit).toHaveBeenCalledTimes(2)
  })

  it('disables the composer and shows the reason when the session is not live', () => {
    const onSubmit = vi.fn<(submission: ComposerSubmission) => Promise<void>>(async (): Promise<void> => undefined)
    const { composer, textarea, sendButton, reasonElement } = mountComposer({ onSubmit })
    typeDraft({ textarea, text: 'Typed before the session stopped' })

    composer.update({ enabled: false, reason: 'Session is stopped. Resume it to send.' })
    pressEnter({ textarea })

    expect(textarea.disabled).toBe(true)
    expect(sendButton.disabled).toBe(true)
    expect(reasonElement.textContent).toBe('Session is stopped. Resume it to send.')
    expect(onSubmit).not.toHaveBeenCalled()
  })

  it('enables the composer again and clears the reason when the session becomes live', () => {
    const { composer, textarea, sendButton, reasonElement } = mountComposer({
      onSubmit: vi.fn(async (): Promise<void> => undefined)
    })
    composer.update({ enabled: false, reason: 'Session is stopped.' })

    composer.update(AVAILABLE)

    expect(textarea.disabled).toBe(false)
    expect(reasonElement.textContent).toBe('')
    typeDraft({ textarea, text: 'Back' })
    expect(sendButton.disabled).toBe(false)
  })

  it('shows the action button while disabled with an action, and reports its click (114 §5.6)', () => {
    const onAction = vi.fn<() => void>()
    const root: HTMLDivElement = document.createElement('div')
    document.body.append(root)
    const composer: Composer = new Composer({ root, onSubmit: vi.fn(async (): Promise<void> => undefined), onAction })

    composer.update({ enabled: false, reason: 'Sub-agents are driven by their orchestrator.', actionLabel: 'Back to Main' })
    const actionButton: HTMLButtonElement = queryRequired<HTMLButtonElement>({ root, selector: '.composer-foot__action' })
    actionButton.click()

    expect(actionButton.hidden).toBe(false)
    expect(actionButton.textContent).toBe('Back to Main')
    expect(onAction).toHaveBeenCalledTimes(1)

    composer.update(AVAILABLE)
    expect(actionButton.hidden).toBe(true)
    root.remove()
  })

  it('restores a failed draft into an empty composer', () => {
    const { composer, textarea } = mountComposer({ onSubmit: vi.fn(async (): Promise<void> => undefined) })

    composer.restoreDraft({ text: 'List the files here' })

    expect(textarea.value).toBe('List the files here')
  })

  it('keeps text typed during the send and places the restored draft above it', () => {
    const { composer, textarea } = mountComposer({ onSubmit: vi.fn(async (): Promise<void> => undefined) })
    typeDraft({ textarea, text: 'Typed while sending' })

    composer.restoreDraft({ text: 'Failed prompt' })

    expect(textarea.value).toBe('Failed prompt\nTyped while sending')
  })

  it('focuses the message box', () => {
    const { composer, textarea } = mountComposer({ onSubmit: vi.fn(async (): Promise<void> => undefined) })

    composer.focus()

    expect(document.activeElement).toBe(textarea)
  })
})
