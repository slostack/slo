import { buildElement } from '../dom/buildElement'
import { describeReadOnlyReason } from './editorIntent'
import type { OpenDocument } from './editorWorkspace'

/** The middle mouse button: closes a tab, as in every editor. */
const MIDDLE_BUTTON: number = 1

export interface FileTabsOptions {
  readonly onActivate: (input: { readonly documentId: string }) => void
  readonly onClose: (input: { readonly documentId: string }) => void
}

/**
 * The row of open files (114 §6.5.1). Each tab names its file; its tooltip is the path, or the read-only
 * reason when there is one. A dot marks unsaved text (114.a.5). Click activates; the × button or a middle click
 * asks to close.
 */
export class FileTabs {
  readonly element: HTMLElement = buildElement({ tagName: 'div', className: 'file-tabs', attributes: { role: 'tablist' } })
  private readonly options: FileTabsOptions

  constructor(options: FileTabsOptions) {
    this.options = options
    this.element.addEventListener('click', (event: MouseEvent): void => this.handleClick({ event }))
    this.element.addEventListener('auxclick', (event: MouseEvent): void => {
      const documentId: string | null = documentIdOf({ target: event.target })
      if (event.button === MIDDLE_BUTTON && documentId !== null) this.options.onClose({ documentId })
    })
  }

  render({ documents, activeDocumentId }: { readonly documents: readonly OpenDocument[]; readonly activeDocumentId: string | null }): void {
    this.element.replaceChildren(...documents.map((document: OpenDocument) => buildTab({ document, isActive: document.documentId === activeDocumentId })))
  }

  private handleClick({ event }: { readonly event: MouseEvent }): void {
    const documentId: string | null = documentIdOf({ target: event.target })
    if (documentId === null) return
    const isCloseButton: boolean = event.target instanceof Element && event.target.closest('.file-tab__close') !== null
    if (isCloseButton) this.options.onClose({ documentId })
    else this.options.onActivate({ documentId })
  }
}

function buildTab({ document, isActive }: { readonly document: OpenDocument; readonly isActive: boolean }): HTMLElement {
  const name: string = document.path.slice(document.path.lastIndexOf('/') + 1)
  const tooltip: string =
    document.readOnlyReason === null ? document.path : `${document.path} — ${describeReadOnlyReason({ reason: document.readOnlyReason })}`
  const classNames: string[] = ['file-tab', ...(isActive ? ['file-tab--active'] : []), ...(document.hasUnsavedChanges ? ['file-tab--dirty'] : [])]
  return buildElement({
    tagName: 'div',
    className: classNames.join(' '),
    attributes: { role: 'tab', 'aria-selected': String(isActive), title: tooltip, 'data-document-id': document.documentId, 'data-status': document.status.kind },
    children: [
      buildElement({ tagName: 'span', className: 'file-tab__name', text: name }),
      ...(document.hasUnsavedChanges ? [buildElement({ tagName: 'span', className: 'file-tab__dirty', text: '●', attributes: { 'aria-label': 'Unsaved changes' } })] : []),
      buildElement({ tagName: 'button', className: 'file-tab__close', text: '×', attributes: { type: 'button', 'aria-label': `Close ${name}` } })
    ]
  })
}

function documentIdOf({ target }: { readonly target: EventTarget | null }): string | null {
  if (!(target instanceof Element)) return null
  return target.closest<HTMLElement>('[data-document-id]')?.dataset.documentId ?? null
}
