// @vitest-environment jsdom
import DOMPurify from 'dompurify'
import { describe, expect, it, vi } from 'vitest'
import { createCodeHighlighter } from '../src/renderer/src/markdown/highlighter/codeHighlighter'
import { createHighlightJsEngine } from '../src/renderer/src/markdown/highlighter/highlightJsAdapter'
import type { CodeHighlighter } from '../src/renderer/src/markdown/highlighter/types'
import {
  DIAGRAM_KEY_ATTRIBUTE,
  diagramSourceFor,
  fenceKindOf,
  renderMarkdown
} from '../src/renderer/src/markdown/renderMarkdown'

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

/** The sanitized HTML of one assistant block that holds a single mermaid fence with the given source. */
function diagramFence({ label }: { readonly label: string }): string {
  return '```mermaid\nflowchart LR\n  ' + label + ' --> Done\n```'
}

function diagramKeyOf({ container }: { readonly container: HTMLElement }): string | null {
  return container.querySelector('figure.diagram')?.getAttribute(DIAGRAM_KEY_ATTRIBUTE) ?? null
}

describe('fenceKindOf (113.a.2.10 §3, §4)', () => {
  it('WHEN the info string is mermaid in any letter case THEN the fence is a mermaid fence', () => {
    const content: string = 'flowchart LR\n  A --> B\n'

    expect(fenceKindOf({ info: 'mermaid', content, isClosed: true })).toBe('mermaid')
    expect(fenceKindOf({ info: 'Mermaid', content, isClosed: true })).toBe('mermaid')
    expect(fenceKindOf({ info: 'MERMAID', content, isClosed: true })).toBe('mermaid')
  })

  it('WHEN the info string is diff and the body has a hunk header THEN the fence is a diff fence', () => {
    expect(fenceKindOf({ info: 'diff', content: '@@ -1 +1 @@\n-a\n+b\n', isClosed: true })).toBe('diff')
  })

  it('WHEN the info string is patch and the body has change lines THEN the fence is a diff fence', () => {
    expect(fenceKindOf({ info: 'patch', content: '-old\n+new\n', isClosed: true })).toBe('diff')
  })

  it('WHEN the diff fence body is plain text THEN the fence is a code fence (A8)', () => {
    expect(fenceKindOf({ info: 'diff', content: 'Nothing changed here.\n', isClosed: true })).toBe('code')
  })

  it('WHEN the info string names another language THEN the fence is a code fence even with change lines', () => {
    expect(fenceKindOf({ info: 'ts', content: '-old\n+new\n', isClosed: true })).toBe('code')
    expect(fenceKindOf({ info: '', content: '+new\n', isClosed: true })).toBe('code')
  })

  it('WHEN the diff info string names a second language THEN the first word decides the kind', () => {
    expect(fenceKindOf({ info: 'diff ts', content: '+new\n', isClosed: true })).toBe('diff')
  })

  it('WHEN a mermaid or diff fence is still open THEN the fence is a code fence until it closes', () => {
    expect(fenceKindOf({ info: 'mermaid', content: 'flowchart LR\n  A --> B\n', isClosed: false })).toBe('code')
    expect(fenceKindOf({ info: 'diff', content: '-old\n+new\n', isClosed: false })).toBe('code')
  })
})

describe('open fences while an answer streams (113.a.2.10 §3 "Immediately")', () => {
  it('WHEN a mermaid fence has no closing line yet THEN it renders as a code card and no slot', () => {
    const container: HTMLElement = renderIntoElement({ source: 'Intro\n\n```mermaid\nflowchart LR\n  A --> B' })

    expect(container.querySelector('figure.diagram')).toBeNull()
    expect(container.querySelector('.codecard pre code')?.textContent).toContain('A --> B')
  })

  it('WHEN a diff fence has no closing line yet THEN it renders as a code card and no diff view', () => {
    const container: HTMLElement = renderIntoElement({ source: '```diff\n' + GIT_DIFF })

    expect(container.querySelector('.codecard--diff')).toBeNull()
    expect(container.querySelector('.codecard pre code')?.textContent).toContain('return 2')
  })

  it('WHEN a four-backtick mermaid fence ends in a three-backtick line THEN it is still open', () => {
    const container: HTMLElement = renderIntoElement({ source: '````mermaid\nflowchart LR\n  A --> B\n```' })

    expect(container.querySelector('figure.diagram')).toBeNull()
  })

  it('WHEN a mermaid fence inside a list item or a quote is closed THEN it becomes a slot', () => {
    const inList: HTMLElement = renderIntoElement({ source: '- item\n\n  ```mermaid\n  flowchart LR\n    A --> B\n  ```\n' })
    const inQuote: HTMLElement = renderIntoElement({ source: '> ```mermaid\n> flowchart LR\n>   A --> B\n> ```\n' })

    expect(inList.querySelector('figure.diagram')).not.toBeNull()
    expect(inQuote.querySelector('figure.diagram')).not.toBeNull()
  })

  it('WHEN a closed mermaid fence uses Windows line endings or tildes THEN it becomes a slot', () => {
    const windows: HTMLElement = renderIntoElement({ source: '```mermaid\r\nflowchart LR\r\n  A --> B\r\n```\r\n' })
    const tildes: HTMLElement = renderIntoElement({ source: '~~~mermaid\nflowchart LR\n  A --> B\n~~~' })

    expect(windows.querySelector('figure.diagram')).not.toBeNull()
    expect(tildes.querySelector('figure.diagram')).not.toBeNull()
  })
})

describe('DOMPurify instance of renderMarkdown (mermaid shares the default one)', () => {
  it('WHEN another library adds a hook to the default DOMPurify THEN a chat link keeps its own rel', () => {
    DOMPurify.addHook('afterSanitizeAttributes', (node: Element): void => {
      if (node.tagName === 'A') node.setAttribute('rel', 'noopener')
    })
    try {
      const container: HTMLElement = renderIntoElement({ source: '[site](https://example.com)' })

      expect(container.querySelector('a')?.getAttribute('rel')).toBe('noopener noreferrer')
    } finally {
      DOMPurify.removeAllHooks()
    }
  })

  it('WHEN another library sanitizes with the default DOMPurify THEN the chat link rule does not strip its fragment links', () => {
    expect(DOMPurify.sanitize('<a href="#top">top</a>')).toContain('href="#top"')
  })
})

describe('mermaid diagram slot (113.a.2.10 §3)', () => {
  it('WHEN a mermaid fence is rendered THEN it becomes a slot with an empty canvas and the source code card', () => {
    const container: HTMLElement = renderIntoElement({ source: diagramFence({ label: 'A' }) })

    const slot: Element | null = container.querySelector('figure.diagram')
    expect(slot?.getAttribute(DIAGRAM_KEY_ATTRIBUTE)).toMatch(/^[0-9a-f]{16}$/)
    expect(slot?.querySelector('.diagram__canvas')?.childElementCount).toBe(0)
    expect(slot?.querySelector('.diagram__source .codecard pre code')?.textContent?.trim()).toBe('flowchart LR\n  A --> Done')
  })

  it('WHEN the same mermaid source is rendered twice THEN both slots carry the same key', () => {
    const first: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'SameKey' }) }) })
    const second: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'SameKey' }) }) })

    expect(first).not.toBeNull()
    expect(second).toBe(first)
  })

  it('WHEN two different mermaid sources are rendered THEN their keys differ', () => {
    const first: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'KeyOne' }) }) })
    const second: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'KeyTwo' }) }) })

    expect(first).not.toBe(second)
  })

  it('WHEN a slot key is looked up THEN the source registered for it is returned', () => {
    const key: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'Lookup' }) }) })

    expect(key).not.toBeNull()
    expect(diagramSourceFor({ key: key ?? '' })).toBe('flowchart LR\n  Lookup --> Done\n')
  })

  it('WHEN an unknown key is looked up THEN null is returned', () => {
    expect(diagramSourceFor({ key: 'ffffffffffffffff' })).toBeNull()
  })

  it('WHEN more than 200 diagram sources are rendered THEN the oldest source is forgotten', () => {
    const oldestKey: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'Oldest' }) }) })
    for (let index: number = 0; index < 200; index += 1) {
      renderIntoElement({ source: diagramFence({ label: `Bulk${index}` }) })
    }

    expect(diagramSourceFor({ key: oldestKey ?? '' })).toBeNull()
  })

  it('WHEN a stored source is read before the limit is reached THEN it outlives the unread one', () => {
    const unreadKey: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'Unread' }) }) })
    const readKey: string | null = diagramKeyOf({ container: renderIntoElement({ source: diagramFence({ label: 'Read' }) }) })
    for (let index: number = 0; index < 198; index += 1) {
      renderIntoElement({ source: diagramFence({ label: `Filler${index}` }) })
    }
    // The registry now holds exactly 200 sources. Reading one makes it the most recent.
    expect(diagramSourceFor({ key: readKey ?? '' })).not.toBeNull()

    renderIntoElement({ source: diagramFence({ label: 'Overflow' }) })

    expect(diagramSourceFor({ key: readKey ?? '' })).not.toBeNull()
    expect(diagramSourceFor({ key: unreadKey ?? '' })).toBeNull()
  })

  it('WHEN the mermaid source holds HTML THEN the code card shows it as text and no script is created', () => {
    const container: HTMLElement = renderIntoElement({ source: '```mermaid\n<script>alert(1)</script>\n```' })

    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('.diagram__source pre code')?.textContent).toContain('<script>alert(1)</script>')
  })
})

/** A `git diff` as the /diff command shows it (113.a.2.6): one file, one hunk. */
const GIT_DIFF: string = [
  'diff --git a/src/app.py b/src/app.py',
  'index 3f2a1b0..9c8d7e6 100644',
  '--- a/src/app.py',
  '+++ b/src/app.py',
  '@@ -1,2 +1,2 @@',
  ' def run():',
  '-    return 1',
  '+    return 2'
].join('\n')

describe('diff fence dispatch (113.a.2.10 A7, A8)', () => {
  it('WHEN a /diff result is rendered as a diff fence THEN it renders as the diff view (A7)', () => {
    const container: HTMLElement = renderIntoElement({ source: '```diff\n' + GIT_DIFF + '\n```' })

    expect(container.querySelector('.codecard--diff .diff-file__path')?.textContent).toBe('src/app.py')
    expect(container.querySelectorAll('tbody.diff-rows--unified tr.diff-line--add')).toHaveLength(1)
    expect(container.querySelectorAll('tbody.diff-rows--unified tr.diff-line--del')).toHaveLength(1)
  })

  it('WHEN a diff fence holds plain text THEN it renders as a normal code card (A8)', () => {
    const container: HTMLElement = renderIntoElement({ source: '```diff\nNothing changed here.\n```' })

    expect(container.querySelector('.codecard')).not.toBeNull()
    expect(container.querySelector('.codecard--diff')).toBeNull()
    expect(container.querySelector('.codecard pre code')?.textContent?.trim()).toBe('Nothing changed here.')
  })
})

describe('snippet cards in Markdown (114 §2.4, §3.4)', () => {
  function freshHighlighter(): CodeHighlighter {
    return createCodeHighlighter({ engine: createHighlightJsEngine() })
  }

  function renderWith({ source, highlighter }: { readonly source: string; readonly highlighter: CodeHighlighter }): HTMLElement {
    const container: HTMLDivElement = document.createElement('div')
    container.innerHTML = renderMarkdown({ source, highlighter })
    return container
  }

  it('WHEN a closed fence is first rendered THEN it is a plain card with a key, and coloured once the highlighter settled', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const source: string = '```ts src/a.ts:40\nconst answer = 42\n```'

    const first: Element | null = renderWith({ source, highlighter }).querySelector('.codecard--snippet')
    expect(first?.getAttribute('data-highlight')).toBe('pending')
    expect(first?.getAttribute('data-snippet-key')).toMatch(/^typescript:[0-9a-f]+:18$/)
    expect(first?.querySelector('.hljs-keyword')).toBeNull()

    await highlighter.settled()

    const second: Element | null = renderWith({ source, highlighter }).querySelector('.codecard--snippet')
    expect(second?.hasAttribute('data-highlight')).toBe(false)
    expect(second?.querySelector('.hljs-keyword')?.textContent).toBe('const')
  })

  it('WHEN a fence is still open THEN no highlight is ever asked for', () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const highlight = vi.spyOn(highlighter, 'highlight')

    renderWith({ source: 'Intro\n\n```ts\nconst a = 1', highlighter })

    expect(highlight).not.toHaveBeenCalled()
  })

  it('WHEN the card passes DOMPurify THEN data-action, data-n and class names survive', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const source: string = '```ts\nconst a = 1\nlet b = 2\n```'
    renderWith({ source, highlighter })
    await highlighter.settled()

    const card: Element | null = renderWith({ source, highlighter }).querySelector('.codecard--snippet')

    expect([...(card?.querySelectorAll('[data-action]') ?? [])].map((button: Element): string | null => button.getAttribute('data-action'))).toEqual([
      'toggle-lines',
      'toggle-wrap',
      'copy'
    ])
    expect(card?.querySelector('.code-line')?.getAttribute('data-n')).toBe('1')
    expect(card?.querySelector('.hljs-keyword')).not.toBeNull()
    expect(card?.getAttribute('data-fence-info')).toBe('ts')
  })
})

describe('file links in replies (114.a.6)', () => {
  function renderIn({ source, worktreePath }: { readonly source: string; readonly worktreePath: string | null }): HTMLElement {
    const element: HTMLElement = document.createElement('div')
    element.innerHTML = renderMarkdown({ source, worktreePath })
    return element
  }

  it('turns an inline code path into an open-in-editor button that survives sanitizing', () => {
    const link: HTMLElement | null = renderIn({ source: 'See `src/auth/session.ts:44` for the fix.', worktreePath: '/work/slo' }).querySelector('button.file-link')

    expect(link?.dataset).toMatchObject({ action: 'open-in-editor', path: 'src/auth/session.ts', line: '44', mode: 'file' })
    expect(link?.textContent).toBe('src/auth/session.ts:44')
  })

  it('keeps ordinary inline code, code inside a fence, and every span when no session is viewed', () => {
    expect(renderIn({ source: 'Use `e.g.` and `foo.bar()` here.', worktreePath: '/work/slo' }).querySelector('button.file-link')).toBeNull()
    expect(renderIn({ source: '```\nsrc/a.ts\n```\n', worktreePath: '/work/slo' }).querySelector('button.file-link')).toBeNull()
    expect(renderIn({ source: 'See `src/a.ts`.', worktreePath: null }).querySelector('code')?.textContent).toBe('src/a.ts')
    expect(renderIn({ source: 'See `src/a.ts`.', worktreePath: null }).querySelector('button.file-link')).toBeNull()
  })
})
