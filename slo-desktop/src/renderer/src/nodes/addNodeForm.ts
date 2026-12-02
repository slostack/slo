import type { ZodIssue } from 'zod'
import { AddRemoteNodeInputSchema, type AddRemoteNodeInput } from '../../../shared/contract'
import { bridgeErrorCodeOf, describeError } from '../app/bridgeErrors'
import { buildElement } from '../dom/buildElement'
import '../styles/nodes.css'

/**
 * The inline "Add remote node" panel (113.a.2.9 §7.2). `parseAddNodeForm` turns the typed text into the
 * input the bridge takes, or into one fixed message per invalid field. `AddNodePanel` shows the form and
 * passes the valid input to its owner; a refusal from the owner stays on the form.
 */

/** The fields of the add-node form. Each name is the matching `AddRemoteNodeInput` key. */
export type AddNodeFormField = 'label' | 'sshHost' | 'sshPort' | 'sshUser' | 'identityFile' | 'sloPath'
/** The text of every field, as typed. Empty strings mean a field was left blank. */
export type AddNodeFormValues = Readonly<Record<AddNodeFormField, string>>
/** The result of parsing the form: the valid input, or the message of each invalid field. */
export type AddNodeFormParse =
  | { readonly ok: true; readonly input: AddRemoteNodeInput }
  | { readonly ok: false; readonly fieldErrors: Partial<Record<AddNodeFormField, string>> }

/** The fixed message per field (113.a.2.9 §11.4). The text says what the user can change. */
export const ADD_NODE_FIELD_ERRORS: Readonly<Record<AddNodeFormField, string>> = {
  label: 'Enter a name of 1 to 64 characters.',
  sshHost: 'Enter a host name, address or SSH alias, without a user or spaces.',
  sshPort: 'Enter a port from 1 to 65535, or leave it empty.',
  sshUser: 'Enter a user name without spaces, or leave it empty.',
  identityFile: 'Enter a path that starts with / or ~/, or leave it empty.',
  sloPath: 'Enter slo, an absolute path or a ~/ path, using letters, digits and . _ + - / only.'
}

/** Top to bottom, as the form shows them. */
const ADD_NODE_FORM_FIELDS: readonly AddNodeFormField[] = ['label', 'sshHost', 'sshPort', 'sshUser', 'identityFile', 'sloPath']

/** What the form shows for one field. */
interface FieldSpec {
  readonly labelText: string
  readonly placeholder: string
  /** Only Host is required (113.a.2.9 §7.2). */
  readonly isRequired: boolean
}

const FIELD_SPECS: Readonly<Record<AddNodeFormField, FieldSpec>> = {
  label: { labelText: 'Name', placeholder: 'devbox', isRequired: false },
  sshHost: { labelText: 'Host', placeholder: 'devbox.example.com or an SSH alias', isRequired: true },
  sshPort: { labelText: 'Port', placeholder: '22', isRequired: false },
  sshUser: { labelText: 'User', placeholder: 'from ~/.ssh/config', isRequired: false },
  identityFile: { labelText: 'Identity file', placeholder: '~/.ssh/id_ed25519', isRequired: false },
  sloPath: { labelText: 'Slo command', placeholder: 'slo', isRequired: false }
}

const DIGITS_ONLY_PATTERN: RegExp = /^\d+$/
const NODE_ALREADY_ADDED_TEXT: string = 'This node is already in the list.'
const NODE_LIMIT_REACHED_TEXT: string = 'You can add at most 16 remote nodes.'
const HELP_TEXT: string = 'Uses your ssh-agent and ~/.ssh/config. The host key must already be in known_hosts.'

/**
 * Validates the typed values and builds the add-node input (113.a.2.9 §4.1 and §11.4).
 *
 * Every value is trimmed first. A blank Name takes the Host. A blank optional field becomes `null`,
 * which means "use ssh's own setting". The port must be digits only, so `22a` is refused here before the
 * schema sees it. The schema checks everything else. Each field keeps one message, the fixed one for it.
 *
 * @param {object} input - The raw form values.
 * @param {AddNodeFormValues} input.values - The text of each field as typed, before trimming.
 * @returns {AddNodeFormParse} The input when every field is valid; otherwise the message of each invalid field.
 */
export function parseAddNodeForm({ values }: { readonly values: AddNodeFormValues }): AddNodeFormParse {
  const trimmed: AddNodeFormValues = trimValues({ values })
  const port: PortReading = readPort({ text: trimmed.sshPort })
  const result = AddRemoteNodeInputSchema.safeParse({
    label: trimmed.label === '' ? trimmed.sshHost : trimmed.label,
    sshHost: trimmed.sshHost,
    sshPort: port.ok ? port.port : null,
    sshUser: nullIfEmpty({ text: trimmed.sshUser }),
    identityFile: nullIfEmpty({ text: trimmed.identityFile }),
    sloPath: nullIfEmpty({ text: trimmed.sloPath })
  })
  if (result.success && port.ok) return { ok: true, input: result.data }
  return {
    ok: false,
    fieldErrors: {
      ...(result.success ? {} : fieldErrorsOf({ issues: result.error.issues, values: trimmed })),
      ...(port.ok ? {} : { sshPort: ADD_NODE_FIELD_ERRORS.sshPort })
    }
  }
}

/** What the panel needs from its owner. */
export interface AddNodePanelOptions {
  /**
   * Sends the node. The panel closes and resets when it resolves. When it rejects, the panel shows the
   * error text in the form and stays open with the typed values.
   */
  readonly onSubmit: (input: AddRemoteNodeInput) => Promise<void>
}

/**
 * The "Add remote node" dialog. It owns the form, its messages and the submit guard. It does not call the
 * bridge: the owner passes `onSubmit`, which sends the input and rejects when the node is refused.
 */
export class AddNodePanel {
  readonly element: HTMLElement
  private readonly options: AddNodePanelOptions
  private readonly form: HTMLFormElement
  private readonly fieldViews: FieldViews
  private readonly submitButton: HTMLButtonElement
  private readonly formErrorElement: HTMLElement
  /** True from a submit until `onSubmit` settles. A second submit in that window does nothing. */
  private isSubmitting: boolean = false

  constructor(options: AddNodePanelOptions) {
    this.options = options
    const idPrefix: string = `add-node-${crypto.randomUUID()}`
    const headingId: string = `${idPrefix}-title`
    this.fieldViews = buildFieldViews({ idPrefix })
    this.formErrorElement = buildElement({
      tagName: 'p',
      className: 'add-node__form-error',
      attributes: { role: 'alert', hidden: '' }
    })
    this.submitButton = buildElement({
      tagName: 'button',
      className: 'btn btn--primary',
      attributes: { type: 'submit' },
      text: 'Add node'
    })
    const cancelButton: HTMLButtonElement = buildElement({
      tagName: 'button',
      className: 'btn',
      attributes: { type: 'button' },
      text: 'Cancel'
    })
    this.form = buildElement({
      tagName: 'form',
      className: 'add-node__form',
      attributes: { novalidate: '' },
      children: [
        ...ADD_NODE_FORM_FIELDS.map((field: AddNodeFormField): HTMLElement => this.fieldViews[field].row),
        buildElement({ tagName: 'p', className: 'add-node__help', text: HELP_TEXT }),
        this.formErrorElement,
        buildElement({ tagName: 'div', className: 'add-node__actions', children: [this.submitButton, cancelButton] })
      ]
    })
    this.element = buildElement({
      tagName: 'section',
      className: 'add-node',
      attributes: { role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': headingId, hidden: '' },
      children: [buildElement({ tagName: 'h2', className: 'add-node__title', attributes: { id: headingId }, text: 'Add remote node' }), this.form]
    })

    this.form.addEventListener('submit', (event: Event): void => {
      event.preventDefault()
      void this.submitForm()
    })
    cancelButton.addEventListener('click', (): void => this.close())
    this.element.addEventListener('keydown', (event: KeyboardEvent): void => {
      if (event.key === 'Escape') this.close()
    })
  }

  /**
   * Shows the panel with no messages and focuses Host, the one field every node needs. A refusal that
   * arrived after the panel was cancelled belongs to an earlier attempt, so it is not shown again.
   */
  open(): void {
    this.clearMessages()
    this.element.hidden = false
    this.fieldViews.sshHost.input.focus()
  }

  /** Hides the panel and clears its messages. The typed values stay until a node is added. */
  close(): void {
    this.element.hidden = true
    this.clearMessages()
  }

  /**
   * Validates the form and sends the input once. A refused send keeps the values and shows the refusal;
   * a sent node resets and closes the panel. A submit while one is pending does nothing.
   */
  private async submitForm(): Promise<void> {
    if (this.isSubmitting) return
    this.clearMessages()
    const parsed: AddNodeFormParse = parseAddNodeForm({ values: this.readValues() })
    if (!parsed.ok) {
      this.showFieldErrors({ fieldErrors: parsed.fieldErrors })
      return
    }
    this.setSubmitting({ isSubmitting: true })
    try {
      await this.options.onSubmit(parsed.input)
      this.form.reset()
      this.close()
    } catch (error: unknown) {
      this.showFormError({ message: submitFailureText({ error }) })
    } finally {
      this.setSubmitting({ isSubmitting: false })
    }
  }

  private setSubmitting({ isSubmitting }: { readonly isSubmitting: boolean }): void {
    this.isSubmitting = isSubmitting
    this.submitButton.disabled = isSubmitting
  }

  private readValues(): AddNodeFormValues {
    return {
      label: this.fieldViews.label.input.value,
      sshHost: this.fieldViews.sshHost.input.value,
      sshPort: this.fieldViews.sshPort.input.value,
      sshUser: this.fieldViews.sshUser.input.value,
      identityFile: this.fieldViews.identityFile.input.value,
      sloPath: this.fieldViews.sloPath.input.value
    }
  }

  private showFieldErrors({ fieldErrors }: { readonly fieldErrors: Partial<Record<AddNodeFormField, string>> }): void {
    for (const field of ADD_NODE_FORM_FIELDS) {
      showFieldError({ view: this.fieldViews[field], message: fieldErrors[field] ?? null })
    }
  }

  private showFormError({ message }: { readonly message: string | null }): void {
    this.formErrorElement.textContent = message ?? ''
    this.formErrorElement.hidden = message === null
  }

  private clearMessages(): void {
    this.showFieldErrors({ fieldErrors: {} })
    this.showFormError({ message: null })
  }
}

/** The port as typed: blank (ssh's own port), digits, or something that is not a port. */
type PortReading = { readonly ok: true; readonly port: number | null } | { readonly ok: false }

interface FieldView {
  readonly row: HTMLElement
  readonly input: HTMLInputElement
  readonly errorElement: HTMLElement
}

type FieldViews = Readonly<Record<AddNodeFormField, FieldView>>

function trimValues({ values }: { readonly values: AddNodeFormValues }): AddNodeFormValues {
  return {
    label: values.label.trim(),
    sshHost: values.sshHost.trim(),
    sshPort: values.sshPort.trim(),
    sshUser: values.sshUser.trim(),
    identityFile: values.identityFile.trim(),
    sloPath: values.sloPath.trim()
  }
}

function readPort({ text }: { readonly text: string }): PortReading {
  if (text === '') return { ok: true, port: null }
  if (!DIGITS_ONLY_PATTERN.test(text)) return { ok: false }
  return { ok: true, port: Number(text) }
}

function nullIfEmpty({ text }: { readonly text: string }): string | null {
  return text === '' ? null : text
}

/**
 * One fixed message per field, from the first schema issue on that field.
 *
 * A blank Name only comes from a blank Host. When both are blank the Host message already says what is
 * missing, so the Name gets no message of its own.
 */
function fieldErrorsOf({
  issues,
  values
}: {
  readonly issues: readonly ZodIssue[]
  readonly values: AddNodeFormValues
}): Partial<Record<AddNodeFormField, string>> {
  const errors: Partial<Record<AddNodeFormField, string>> = {}
  for (const issue of issues) {
    const field: string | number | undefined = issue.path[0]
    if (!isAddNodeFormField(field) || isNameCoveredByBlankHost({ field, values })) continue
    errors[field] = ADD_NODE_FIELD_ERRORS[field]
  }
  return errors
}

function isAddNodeFormField(key: string | number | undefined): key is AddNodeFormField {
  return ADD_NODE_FORM_FIELDS.some((field: AddNodeFormField): boolean => field === key)
}

function isNameCoveredByBlankHost({
  field,
  values
}: {
  readonly field: AddNodeFormField
  readonly values: AddNodeFormValues
}): boolean {
  return field === 'label' && values.label === '' && values.sshHost === ''
}

/** The text the panel shows for a refusal. The two named refusals have fixed wording (113.a.2.9 §7.2). */
function submitFailureText({ error }: { readonly error: unknown }): string {
  switch (bridgeErrorCodeOf(error)) {
    case 'node_already_added':
      return NODE_ALREADY_ADDED_TEXT
    case 'node_limit_reached':
      return NODE_LIMIT_REACHED_TEXT
    default:
      return describeError(error)
  }
}

function showFieldError({ view, message }: { readonly view: FieldView; readonly message: string | null }): void {
  view.errorElement.textContent = message ?? ''
  view.errorElement.hidden = message === null
  if (message === null) {
    view.input.removeAttribute('aria-invalid')
    view.input.removeAttribute('aria-describedby')
    return
  }
  view.input.setAttribute('aria-invalid', 'true')
  view.input.setAttribute('aria-describedby', view.errorElement.id)
}

function buildFieldViews({ idPrefix }: { readonly idPrefix: string }): FieldViews {
  return {
    label: buildFieldView({ idPrefix, field: 'label' }),
    sshHost: buildFieldView({ idPrefix, field: 'sshHost' }),
    sshPort: buildFieldView({ idPrefix, field: 'sshPort' }),
    sshUser: buildFieldView({ idPrefix, field: 'sshUser' }),
    identityFile: buildFieldView({ idPrefix, field: 'identityFile' }),
    sloPath: buildFieldView({ idPrefix, field: 'sloPath' })
  }
}

function buildFieldView({ idPrefix, field }: { readonly idPrefix: string; readonly field: AddNodeFormField }): FieldView {
  const spec: FieldSpec = FIELD_SPECS[field]
  const inputId: string = `${idPrefix}-${field}`
  const input: HTMLInputElement = buildElement({
    tagName: 'input',
    className: 'add-node__input',
    attributes: {
      id: inputId,
      name: field,
      type: 'text',
      placeholder: spec.placeholder,
      autocomplete: 'off',
      autocapitalize: 'off',
      spellcheck: 'false',
      ...(spec.isRequired ? { 'aria-required': 'true' } : {})
    }
  })
  const errorElement: HTMLElement = buildElement({
    tagName: 'p',
    className: 'add-node__error',
    attributes: { id: `${inputId}-error`, hidden: '' }
  })
  const row: HTMLElement = buildElement({
    tagName: 'div',
    className: 'add-node__field',
    children: [
      buildElement({ tagName: 'label', className: 'add-node__label', attributes: { for: inputId }, text: spec.labelText }),
      input,
      errorElement
    ]
  })
  return { row, input, errorElement }
}
