import DOMPurify, { type UponSanitizeAttributeHookEvent } from 'dompurify'
import hljs from 'highlight.js/lib/common'
import MarkdownIt from 'markdown-it'

/**
 * Markdown for assistant text (113.a.2.1 §7.3). Raw HTML in the source is escaped
 * (`html: false`); links may use only http, https and mailto; fenced code is highlighted
 * inside a `.codecard`; the final HTML passes through DOMPurify. The caller inserts the
 * result with `innerHTML`, so every rule here must keep the output sanitized.
 */

/** The only URL schemes a rendered link or URI attribute may keep. */
const ALLOWED_URL_PATTERN: RegExp = /^(?:https?:|mailto:)/i

export interface RenderMarkdownOptions {
  readonly source: string
}

/** Returns sanitized HTML for one block of assistant text. Never throws for untrusted input. */
export function renderMarkdown({ source }: RenderMarkdownOptions): string {
  const unsafeHtml: string = markdown.render(source)
  // `target` is kept so a link click reaches the window-open handler in the main process.
  return DOMPurify.sanitize(unsafeHtml, { ADD_ATTR: ['target'] })
}

/** Attributes whose value is a URL. Only these are restricted to the allowed schemes. */
const URL_ATTRIBUTE_NAMES: ReadonlySet<string> = new Set(['href', 'src'])

// A hook, not ALLOWED_URI_REGEXP: that option also tests every other attribute value
// (type, start, align...) and would strip them.
DOMPurify.addHook('uponSanitizeAttribute', (_node: Element, data: UponSanitizeAttributeHookEvent): void => {
  if (URL_ATTRIBUTE_NAMES.has(data.attrName) && !ALLOWED_URL_PATTERN.test(data.attrValue.trim())) {
    data.keepAttr = false
  }
})

const markdown: MarkdownIt = createMarkdownRenderer()

function createMarkdownRenderer(): MarkdownIt {
  const renderer: MarkdownIt = new MarkdownIt({ html: false, linkify: true })
  // Rejects javascript:, data: and relative targets for links and images alike.
  renderer.validateLink = (url: string): boolean => ALLOWED_URL_PATTERN.test(url.trim())
  renderer.renderer.rules.table_open = (): string => '<table class="md-table">\n'
  renderer.renderer.rules.fence = (tokens, index) => {
    const token = tokens[index]
    return renderCodeCard({ language: languageOf({ info: token.info }), code: token.content })
  }
  renderer.renderer.rules.link_open = (tokens, index, options, _env, self) => {
    tokens[index].attrSet('target', '_blank')
    tokens[index].attrSet('rel', 'noopener noreferrer')
    return self.renderToken(tokens, index, options)
  }
  return renderer
}

/** The first word of a fence info string is the language; the rest is ignored. */
function languageOf({ info }: { readonly info: string }): string {
  return info.trim().split(/\s+/)[0]
}

function renderCodeCard({ language, code }: { readonly language: string; readonly code: string }): string {
  const codeHtml: string = highlightCode({ language, code })
  return [
    '<figure class="codecard">',
    '<figcaption class="codecard__bar">',
    `<span class="lang">${markdown.utils.escapeHtml(language)}</span>`,
    '<button class="btn btn--ghost" type="button" data-action="copy">Copy</button>',
    '</figcaption>',
    `<pre><code class="hljs">${codeHtml}</code></pre>`,
    '</figure>',
    ''
  ].join('')
}

/** Highlights only languages registered in `highlight.js/lib/common`; anything else is escaped text. */
function highlightCode({ language, code }: { readonly language: string; readonly code: string }): string {
  if (hljs.getLanguage(language) === undefined) return markdown.utils.escapeHtml(code)
  return hljs.highlight(code, { language, ignoreIllegals: true }).value
}
