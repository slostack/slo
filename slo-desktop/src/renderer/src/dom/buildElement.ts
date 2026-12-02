/**
 * Builds one DOM element without HTML strings. Text is always set through `textContent`
 * or a text node, so untrusted history text can never become markup (CSP forbids inline
 * handlers, and no code path here uses `innerHTML` for plain text).
 */

export interface BuildElementOptions<TTagName extends keyof HTMLElementTagNameMap> {
  readonly tagName: TTagName
  readonly className?: string
  /** Plain text content. Never parsed as HTML. */
  readonly text?: string
  readonly attributes?: Readonly<Record<string, string>>
  readonly children?: readonly (Node | string)[]
}

export function buildElement<TTagName extends keyof HTMLElementTagNameMap>(
  options: BuildElementOptions<TTagName>
): HTMLElementTagNameMap[TTagName] {
  const element: HTMLElementTagNameMap[TTagName] = document.createElement(options.tagName)
  if (options.className !== undefined) element.className = options.className
  if (options.text !== undefined) element.textContent = options.text
  for (const [name, value] of Object.entries(options.attributes ?? {})) {
    element.setAttribute(name, value)
  }
  element.append(...(options.children ?? []))
  return element
}
