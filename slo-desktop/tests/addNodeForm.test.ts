// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { DesktopBridgeError, type AddRemoteNodeInput } from '../src/shared/contract'
import {
  ADD_NODE_FIELD_ERRORS,
  AddNodePanel,
  parseAddNodeForm,
  type AddNodeFormField,
  type AddNodeFormValues
} from '../src/renderer/src/nodes/addNodeForm'

/**
 * 113.a.2.9 §7.2, §11.4 and A20: the add form validates each field with the schema, shows one fixed
 * message per field, and keeps the panel open when the bridge refuses the node.
 */

const EMPTY_VALUES: AddNodeFormValues = {
  label: '',
  sshHost: '',
  sshPort: '',
  sshUser: '',
  identityFile: '',
  sloPath: ''
}

function valuesWith(overrides: Partial<AddNodeFormValues>): AddNodeFormValues {
  return { ...EMPTY_VALUES, ...overrides }
}

/** One invalid value for one field, described for the test title. */
interface InvalidFieldCase {
  readonly description: string
  readonly field: AddNodeFormField
  readonly value: string
}

describe('parseAddNodeForm', () => {
  it('WHEN only the host is given THEN the name takes the host and the other fields are null', () => {
    const parsed = parseAddNodeForm({ values: valuesWith({ sshHost: 'devbox' }) })

    expect(parsed).toEqual({
      ok: true,
      input: { label: 'devbox', sshHost: 'devbox', sshPort: null, sshUser: null, identityFile: null, sloPath: null }
    })
  })

  it('WHEN every field is given THEN the input carries the trimmed values and the port as a number', () => {
    const parsed = parseAddNodeForm({
      values: {
        label: '  Build box ',
        sshHost: ' devbox.example.com ',
        sshPort: ' 2222 ',
        sshUser: ' sid ',
        identityFile: '~/.ssh/id_ed25519',
        sloPath: '~/.local/bin/slo'
      }
    })

    expect(parsed).toEqual({
      ok: true,
      input: {
        label: 'Build box',
        sshHost: 'devbox.example.com',
        sshPort: 2222,
        sshUser: 'sid',
        identityFile: '~/.ssh/id_ed25519',
        sloPath: '~/.local/bin/slo'
      }
    })
  })

  it.each<InvalidFieldCase>([
    { description: 'a 65-character name', field: 'label', value: 'x'.repeat(65) },
    { description: 'a host with a user part', field: 'sshHost', value: 'sid@devbox' },
    { description: 'a port with a letter', field: 'sshPort', value: '22a' },
    { description: 'a port above 65535', field: 'sshPort', value: '70000' },
    { description: 'a user with a space', field: 'sshUser', value: 'two words' },
    { description: 'a relative identity file path', field: 'identityFile', value: 'relative/key' },
    { description: 'a slo command with a shell separator', field: 'sloPath', value: 'slo; rm -rf ~' }
  ])('WHEN the field has $description THEN only that field shows its fixed message', ({ field, value }: InvalidFieldCase) => {
    const parsed = parseAddNodeForm({ values: valuesWith({ sshHost: 'devbox', [field]: value }) })

    expect(parsed).toEqual({ ok: false, fieldErrors: { [field]: ADD_NODE_FIELD_ERRORS[field] } })
  })

  it('WHEN the port is 22a THEN the port message is the only message, with the other fields still valid', () => {
    const parsed = parseAddNodeForm({ values: valuesWith({ sshHost: 'devbox', sshPort: '22a' }) })

    expect(parsed).toEqual({ ok: false, fieldErrors: { sshPort: 'Enter a port from 1 to 65535, or leave it empty.' } })
  })

  it('WHEN the name is 65 characters THEN the name message is shown under Name', () => {
    const parsed = parseAddNodeForm({ values: valuesWith({ label: 'x'.repeat(65), sshHost: 'devbox' }) })

    expect(parsed).toEqual({ ok: false, fieldErrors: { label: ADD_NODE_FIELD_ERRORS.label } })
  })

  it('WHEN the host is blank THEN only the host message is shown, not a name message for the same gap', () => {
    const parsed = parseAddNodeForm({ values: EMPTY_VALUES })

    expect(parsed).toEqual({ ok: false, fieldErrors: { sshHost: ADD_NODE_FIELD_ERRORS.sshHost } })
  })

  it('WHEN several fields are invalid THEN each invalid field gets its own message', () => {
    const parsed = parseAddNodeForm({ values: valuesWith({ sshHost: 'sid@devbox', sshPort: '22a' }) })

    expect(parsed).toEqual({
      ok: false,
      fieldErrors: { sshHost: ADD_NODE_FIELD_ERRORS.sshHost, sshPort: ADD_NODE_FIELD_ERRORS.sshPort }
    })
  })
})

interface MountedPanel {
  readonly panel: AddNodePanel
  readonly element: HTMLElement
}

/** Recording `onSubmit`: keeps each input the panel sends, and resolves at once. */
function mountPanel({ onSubmit }: { readonly onSubmit: (input: AddRemoteNodeInput) => Promise<void> }): MountedPanel {
  const panel: AddNodePanel = new AddNodePanel({ onSubmit })
  document.body.append(panel.element)
  return { panel, element: panel.element }
}

afterEach((): void => {
  document.body.replaceChildren()
})

/** The input whose visible label has this exact text. Fails when the label is missing. */
function fieldInput({ root, labelText }: { readonly root: HTMLElement; readonly labelText: string }): HTMLInputElement {
  const label: HTMLLabelElement | undefined = [...root.querySelectorAll('label')].find(
    (candidate: HTMLLabelElement): boolean => candidate.textContent === labelText
  )
  if (label === undefined) throw new Error(`No field labelled ${labelText}`)
  const input: HTMLElement | null = root.ownerDocument.getElementById(label.htmlFor)
  if (!(input instanceof HTMLInputElement)) throw new Error(`The field ${labelText} has no input`)
  return input
}

/** The visible message under a field, or null when the field shows none. */
function visibleErrorFor({ root, labelText }: { readonly root: HTMLElement; readonly labelText: string }): string | null {
  const input: HTMLInputElement = fieldInput({ root, labelText })
  const describedBy: string | null = input.getAttribute('aria-describedby')
  if (describedBy === null) return null
  const message: HTMLElement | null = root.ownerDocument.getElementById(describedBy)
  if (message === null || message.hidden) return null
  return message.textContent
}

function formAlertText(root: HTMLElement): string | null {
  const alert: HTMLElement | null = root.querySelector('[role="alert"]')
  return alert === null || alert.hidden ? null : alert.textContent
}

function buttonNamed({ root, text }: { readonly root: HTMLElement; readonly text: string }): HTMLButtonElement {
  const button: HTMLButtonElement | undefined = [...root.querySelectorAll('button')].find(
    (candidate: HTMLButtonElement): boolean => candidate.textContent === text
  )
  if (button === undefined) throw new Error(`No button ${text}`)
  return button
}

function fillFields({ root, values }: { readonly root: HTMLElement; readonly values: Partial<Record<string, string>> }): void {
  const labelsByField: Record<AddNodeFormField, string> = {
    label: 'Name',
    sshHost: 'Host',
    sshPort: 'Port',
    sshUser: 'User',
    identityFile: 'Identity file',
    sloPath: 'Slo command'
  }
  for (const [field, labelText] of Object.entries(labelsByField)) {
    fieldInput({ root, labelText }).value = values[field] ?? ''
  }
}

async function settle(): Promise<void> {
  await new Promise<void>((resolve: () => void): void => {
    setTimeout(resolve, 0)
  })
}

describe('AddNodePanel', () => {
  it('WHEN the panel is built THEN it is a hidden modal dialog named by its heading', () => {
    const { element } = mountPanel({ onSubmit: async (): Promise<void> => undefined })

    const heading: HTMLElement | null = element.querySelector('h2')
    expect(element.getAttribute('role')).toBe('dialog')
    expect(element.getAttribute('aria-modal')).toBe('true')
    expect(element.hidden).toBe(true)
    expect(heading?.textContent).toBe('Add remote node')
    expect(element.getAttribute('aria-labelledby')).toBe(heading?.id)
  })

  it('WHEN opened THEN it shows the six labelled fields with their placeholders, the help line and Host has focus', () => {
    const { panel, element } = mountPanel({ onSubmit: async (): Promise<void> => undefined })

    panel.open()

    expect(element.hidden).toBe(false)
    expect(['Name', 'Host', 'Port', 'User', 'Identity file', 'Slo command'].map((labelText: string): string =>
      fieldInput({ root: element, labelText }).placeholder
    )).toEqual(['devbox', 'devbox.example.com or an SSH alias', '22', 'from ~/.ssh/config', '~/.ssh/id_ed25519', 'slo'])
    expect(element.textContent).toContain(
      'Uses your ssh-agent and ~/.ssh/config. The host key must already be in known_hosts.'
    )
    expect(document.activeElement).toBe(fieldInput({ root: element, labelText: 'Host' }))
  })

  it('WHEN Cancel is pressed THEN the panel closes and nothing is submitted', () => {
    const submissions: AddRemoteNodeInput[] = []
    const { panel, element } = mountPanel({
      onSubmit: async (input: AddRemoteNodeInput): Promise<void> => {
        submissions.push(input)
      }
    })
    panel.open()

    buttonNamed({ root: element, text: 'Cancel' }).click()

    expect(element.hidden).toBe(true)
    expect(submissions).toEqual([])
  })

  it('WHEN Escape is pressed THEN the panel closes', () => {
    const { panel, element } = mountPanel({ onSubmit: async (): Promise<void> => undefined })
    panel.open()

    element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))

    expect(element.hidden).toBe(true)
  })

  it('WHEN the host is empty and the form is submitted THEN the host message shows, the field is marked invalid and nothing is submitted', async () => {
    const submissions: AddRemoteNodeInput[] = []
    const { panel, element } = mountPanel({
      onSubmit: async (input: AddRemoteNodeInput): Promise<void> => {
        submissions.push(input)
      }
    })
    panel.open()
    fillFields({ root: element, values: { label: 'Build box' } })

    buttonNamed({ root: element, text: 'Add node' }).click()
    await settle()

    const host: HTMLInputElement = fieldInput({ root: element, labelText: 'Host' })
    expect(visibleErrorFor({ root: element, labelText: 'Host' })).toBe(ADD_NODE_FIELD_ERRORS.sshHost)
    expect(host.getAttribute('aria-invalid')).toBe('true')
    expect(submissions).toEqual([])
  })

  it('WHEN a valid form is submitted THEN onSubmit receives the exact input, the panel closes and the fields reset', async () => {
    const submissions: AddRemoteNodeInput[] = []
    const { panel, element } = mountPanel({
      onSubmit: async (input: AddRemoteNodeInput): Promise<void> => {
        submissions.push(input)
      }
    })
    panel.open()
    fillFields({
      root: element,
      values: {
        label: ' Build box ',
        sshHost: 'devbox.example.com',
        sshPort: '2222',
        sshUser: 'sid',
        identityFile: '~/.ssh/id_ed25519',
        sloPath: '~/.local/bin/slo'
      }
    })

    buttonNamed({ root: element, text: 'Add node' }).click()
    await settle()

    expect(submissions).toEqual([
      {
        label: 'Build box',
        sshHost: 'devbox.example.com',
        sshPort: 2222,
        sshUser: 'sid',
        identityFile: '~/.ssh/id_ed25519',
        sloPath: '~/.local/bin/slo'
      }
    ])
    expect(element.hidden).toBe(true)
    expect(fieldInput({ root: element, labelText: 'Host' }).value).toBe('')
  })

  it('WHEN a corrected form is submitted THEN the earlier field messages are cleared', async () => {
    const { panel, element } = mountPanel({ onSubmit: async (): Promise<void> => undefined })
    panel.open()
    buttonNamed({ root: element, text: 'Add node' }).click()
    await settle()
    fillFields({ root: element, values: { sshHost: 'devbox' } })

    buttonNamed({ root: element, text: 'Add node' }).click()
    await settle()

    expect(visibleErrorFor({ root: element, labelText: 'Host' })).toBeNull()
    expect(fieldInput({ root: element, labelText: 'Host' }).getAttribute('aria-invalid')).toBeNull()
  })

  it.each([
    { code: 'node_already_added' as const, message: 'This node is already in the list.' },
    { code: 'node_limit_reached' as const, message: 'You can add at most 16 remote nodes.' }
  ])('WHEN the bridge refuses with $code THEN its fixed text shows in the form, the panel stays open and the values stay', async ({
    code,
    message
  }: {
    readonly code: 'node_already_added' | 'node_limit_reached'
    readonly message: string
  }) => {
    const { panel, element } = mountPanel({
      onSubmit: async (): Promise<void> => {
        throw new DesktopBridgeError({ code, message })
      }
    })
    panel.open()
    fillFields({ root: element, values: { sshHost: 'devbox', label: 'Build box' } })

    buttonNamed({ root: element, text: 'Add node' }).click()
    await settle()

    expect(formAlertText(element)).toBe(message)
    expect(element.hidden).toBe(false)
    expect(fieldInput({ root: element, labelText: 'Host' }).value).toBe('devbox')
  })

  it('WHEN the bridge refuses with another error THEN its message shows in the form', async () => {
    const { panel, element } = mountPanel({
      onSubmit: async (): Promise<void> => {
        throw new DesktopBridgeError({ code: 'node_not_found', message: 'This node is not in the list.' })
      }
    })
    panel.open()
    fillFields({ root: element, values: { sshHost: 'devbox' } })

    buttonNamed({ root: element, text: 'Add node' }).click()
    await settle()

    expect(formAlertText(element)).toBe('This node is not in the list.')
  })

  it('WHEN the panel is cancelled during a send and the refusal arrives later THEN reopening does not show that refusal', async () => {
    let refuseSend: () => void = (): void => undefined
    const { panel, element } = mountPanel({
      onSubmit: (): Promise<void> =>
        new Promise<void>((_resolve: () => void, reject: (error: unknown) => void): void => {
          refuseSend = (): void => reject(new DesktopBridgeError({ code: 'node_already_added', message: 'This node is already in the list.' }))
        })
    })
    panel.open()
    fillFields({ root: element, values: { sshHost: 'devbox' } })
    buttonNamed({ root: element, text: 'Add node' }).click()
    buttonNamed({ root: element, text: 'Cancel' }).click()
    refuseSend()
    await settle()

    panel.open()

    expect(formAlertText(element)).toBeNull()
  })

  it('WHEN a second submit arrives while the first is pending THEN onSubmit is called once', async () => {
    let finishFirstSubmit: () => void = (): void => undefined
    const submissions: AddRemoteNodeInput[] = []
    const { panel, element } = mountPanel({
      onSubmit: (input: AddRemoteNodeInput): Promise<void> => {
        submissions.push(input)
        return new Promise<void>((resolve: () => void): void => {
          finishFirstSubmit = resolve
        })
      }
    })
    panel.open()
    fillFields({ root: element, values: { sshHost: 'devbox' } })
    const form: HTMLFormElement | null = element.querySelector('form')
    if (form === null) throw new Error('The panel has no form')

    buttonNamed({ root: element, text: 'Add node' }).click()
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    finishFirstSubmit()
    await settle()

    expect(submissions).toHaveLength(1)
  })
})
