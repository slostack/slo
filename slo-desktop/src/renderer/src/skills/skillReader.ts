import { buildElement } from '../dom/buildElement'
import { renderMarkdown } from '../markdown/renderMarkdown'

/** One `key: value` of a skill's front matter, as the reader lists it. */
export interface SkillFrontMatterField {
  readonly key: string
  readonly value: string
}

/** A SKILL.md split into its front matter fields and its Markdown body. */
export interface SkillDocument {
  readonly fields: readonly SkillFrontMatterField[]
  readonly body: string
}

const FRONT_MATTER: RegExp = /^---\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/
const FIELD_LINE: RegExp = /^([A-Za-z0-9_-]+):\s?(.*)$/
const CONTINUATION_LINE: RegExp = /^\s+\S/

/**
 * Splits a SKILL.md as the skills loader reads it: a front matter block between `---` lines, then Markdown. The
 * renderer has no YAML parser, so fields are read line by line: `key: value`, with indented lines continuing the
 * previous value (the folded descriptions skills use). Anything else in the block is left out of the list.
 *
 * @returns {SkillDocument} The fields in file order and the body; a file without front matter is all body.
 */
export function splitSkillDocument({ text }: { readonly text: string }): SkillDocument {
  const match: RegExpExecArray | null = FRONT_MATTER.exec(text)
  if (match === null) return { fields: [], body: text }
  const fields: { key: string; value: string }[] = []
  for (const line of match[1].split(/\r?\n/)) {
    const field: RegExpExecArray | null = FIELD_LINE.exec(line)
    const previous: { key: string; value: string } | undefined = fields[fields.length - 1]
    if (field !== null) fields.push({ key: field[1], value: unquote({ value: field[2].trim() }) })
    else if (previous !== undefined && CONTINUATION_LINE.test(line)) previous.value = `${previous.value} ${line.trim()}`.trim()
  }
  return { fields, body: text.slice(match[0].length) }
}

/**
 * The Markdown reader of a skill (114.b.S): its front matter as a definition list, then its body rendered with the
 * chat's own sanitized Markdown renderer.
 *
 * @returns {HTMLElement} A `.skill-reader` element.
 */
export function renderSkillDocument({ text }: { readonly text: string }): HTMLElement {
  const { fields, body } = splitSkillDocument({ text })
  const bodyElement: HTMLElement = buildElement({ tagName: 'div', className: 'md' })
  // renderMarkdown sanitizes its output (DOMPurify), as the chat relies on for every answer.
  bodyElement.innerHTML = renderMarkdown({ source: body })
  const children: HTMLElement[] = fields.length === 0 ? [bodyElement] : [buildFrontMatterList({ fields }), bodyElement]
  return buildElement({ tagName: 'article', className: 'skill-reader', children })
}

function buildFrontMatterList({ fields }: { readonly fields: readonly SkillFrontMatterField[] }): HTMLElement {
  return buildElement({
    tagName: 'dl',
    className: 'skill-front-matter',
    children: fields.flatMap(({ key, value }: SkillFrontMatterField): HTMLElement[] => [
      buildElement({ tagName: 'dt', text: key }),
      buildElement({ tagName: 'dd', text: value })
    ])
  })
}

/** Drops the quotes YAML puts around a scalar that holds `:` or `#`. */
function unquote({ value }: { readonly value: string }): string {
  const quoted: RegExpExecArray | null = /^(['"])(.*)\1$/.exec(value)
  return quoted === null ? value : quoted[2]
}
