// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { renderMarkdown } from '../src/renderer/src/markdown/renderMarkdown'

/** Parses the sanitized HTML the way chatView does, so assertions read the real DOM. */
function renderIntoElement({ source }: { readonly source: string }): HTMLElement {
  const container: HTMLDivElement = document.createElement('div')
  container.innerHTML = renderMarkdown({ source })
  return container
}

describe('renderMarkdown safety (113.a.2.1 §7.3, A10)', () => {
  it('contains no script element when the source contains raw script HTML', () => {
    const container: HTMLElement = renderIntoElement({ source: 'Hello <script>alert(1)</script> world' })

    expect(container.querySelector('script')).toBeNull()
  })

  it('renders no link when the link target is a javascript: URL', () => {
    const container: HTMLElement = renderIntoElement({ source: '[x](javascript:alert(1))' })

    expect(container.querySelectorAll('a')).toHaveLength(0)
  })

  it('renders no image element and no event handler when raw img HTML carries onerror', () => {
    const container: HTMLElement = renderIntoElement({ source: '<img src=x onerror=alert(1)>' })

    expect(container.querySelector('img')).toBeNull()
    expect(container.querySelectorAll('[onerror]')).toHaveLength(0)
  })

  it('keeps an https link and marks it to open outside the app', () => {
    const container: HTMLElement = renderIntoElement({ source: '[docs](https://example.com/docs)' })

    const anchor: Element | null = container.querySelector('a')
    expect(anchor?.getAttribute('href')).toBe('https://example.com/docs')
    expect(anchor?.getAttribute('target')).toBe('_blank')
    expect(anchor?.getAttribute('rel')).toBe('noopener noreferrer')
  })

  it('keeps a mailto link when the source links an address', () => {
    const container: HTMLElement = renderIntoElement({ source: '[mail](mailto:team@example.com)' })

    expect(container.querySelector('a')?.getAttribute('href')).toBe('mailto:team@example.com')
  })

  it('renders a fenced code block inside a codecard with a copy button', () => {
    const container: HTMLElement = renderIntoElement({ source: '```ts\nconst answer = 42\n```' })

    const card: Element | null = container.querySelector('.codecard')
    expect(card?.querySelector('pre code')?.textContent?.trim()).toBe('const answer = 42')
    const copyButton: Element | null | undefined = card?.querySelector('button[data-action="copy"]')
    expect(copyButton?.textContent).toBe('Copy')
    expect(copyButton?.getAttribute('type')).toBe('button')
  })

  it('renders aligned Markdown cells in a semantic table for assistant output', () => {
    const container: HTMLElement = renderIntoElement({
      source: '| Name | Score | Status |\n| :--- | ---: | :---: |\n| Ada | 42 | Ready |'
    })

    const table: HTMLTableElement | null = container.querySelector('table.md-table')
    expect(table).not.toBeNull()
    expect(table?.querySelectorAll('thead th')).toHaveLength(3)
    expect(table?.querySelectorAll('tbody td')).toHaveLength(3)
    expect(table?.querySelector('th:nth-child(1)')?.getAttribute('style')).toContain('text-align:left')
    expect(table?.querySelector('th:nth-child(2)')?.getAttribute('style')).toContain('text-align:right')
    expect(table?.querySelector('th:nth-child(3)')?.getAttribute('style')).toContain('text-align:center')
    expect(table?.querySelector('tbody td:nth-child(2)')?.textContent).toBe('42')
  })

  it('keeps the start number of an ordered list', () => {
    const container: HTMLElement = renderIntoElement({ source: '3. third step' })

    expect(container.querySelector('ol')?.getAttribute('start')).toBe('3')
  })

  it('shows fenced code as text when the code contains HTML', () => {
    const container: HTMLElement = renderIntoElement({ source: '```html\n<script>alert(1)</script>\n```' })

    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('.codecard pre code')?.textContent).toContain('<script>alert(1)</script>')
  })
})
