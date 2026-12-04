import type { editor } from 'monaco-editor'

/** The theme Monaco receives (`editor.defineTheme`). */
export type MonacoThemeData = editor.IStandaloneThemeData

/** The app's colour scheme, picked by `data-theme` on the root element (tokens.css). */
export type ColorScheme = 'light' | 'dark'

/**
 * The colours of code in the app, by role. Each role is one CSS variable of `styles/tokens.css`, the same variable
 * the matching highlight.js class uses there, so Monaco and snippet cards colour the same kind of token alike.
 */
export interface CodePalette {
  readonly foreground: string
  /** `.hljs-comment` */
  readonly comment: string
  /** `.hljs-keyword`, `.hljs-literal` */
  readonly keyword: string
  /** `.hljs-string`, `.hljs-regexp` */
  readonly string: string
  /** `.hljs-title`, `.hljs-name` (tags) */
  readonly title: string
  /** `.hljs-type`, `.hljs-built_in`, `.hljs-meta` */
  readonly type: string
  /** `.hljs-number`, `.hljs-symbol` */
  readonly number: string
  /** `.hljs-deletion` */
  readonly invalid: string
  readonly background: string
  readonly lineNumber: string
  readonly activeLineNumber: string
  readonly selection: string
  readonly lineHighlight: string
  readonly cursor: string
}

/** Where each palette role lives in tokens.css. */
export const CODE_PALETTE_VARIABLES: Readonly<Record<keyof CodePalette, string>> = {
  foreground: '--slo-fg',
  comment: '--slo-fg-muted',
  keyword: '--slo-violet',
  string: '--slo-success',
  title: '--slo-accent',
  type: '--slo-accent-2',
  number: '--slo-orange',
  invalid: '--slo-error',
  background: '--slo-surface',
  lineNumber: '--slo-fg-faint',
  activeLineNumber: '--slo-fg-muted',
  selection: '--app-sel-bg',
  lineHighlight: '--slo-hair-soft',
  cursor: '--app-sel-marker'
}

/**
 * Monaco's Monarch token types mapped onto palette roles. A rule matches its token and every more specific one
 * (`string` covers `string.escape.ts`), so only the exceptions are listed after the general types.
 */
const TOKEN_ROLES: ReadonlyArray<{ readonly token: string; readonly role: keyof CodePalette; readonly fontStyle?: string }> = [
  { token: 'comment', role: 'comment', fontStyle: 'italic' },
  { token: 'keyword', role: 'keyword' },
  { token: 'string', role: 'string' },
  { token: 'regexp', role: 'string' },
  { token: 'number', role: 'number' },
  { token: 'type', role: 'type' },
  { token: 'annotation', role: 'type' },
  { token: 'metatag', role: 'type' },
  { token: 'tag', role: 'title' },
  { token: 'attribute.name', role: 'foreground' },
  { token: 'attribute.value', role: 'string' },
  { token: 'variable', role: 'foreground' },
  { token: 'identifier', role: 'foreground' },
  { token: 'delimiter', role: 'foreground' },
  { token: 'string.key.json', role: 'foreground' },
  { token: 'invalid', role: 'invalid' }
]

/** Monaco accepts `#rrggbb` and `#rrggbbaa` only; any other value is left to the base theme. */
const HEX_COLOR: RegExp = /^#(?:[0-9a-f]{6}|[0-9a-f]{8})$/i

/**
 * The Monaco theme for one colour scheme, from the app's palette.
 *
 * @param {{ scheme: ColorScheme, palette: CodePalette }} options - The scheme picks the base theme (`vs` or
 * `vs-dark`); the palette supplies every colour. A role whose value is not a hex colour is left out.
 * @returns {MonacoThemeData} Theme data for `monaco.editor.defineTheme`.
 */
export function monacoThemeOf({ scheme, palette }: { readonly scheme: ColorScheme; readonly palette: CodePalette }): MonacoThemeData {
  const rules: editor.ITokenThemeRule[] = TOKEN_ROLES.filter(({ role }) => HEX_COLOR.test(palette[role])).map(({ token, role, fontStyle }) => ({
    token,
    foreground: palette[role].slice(1),
    ...(fontStyle === undefined ? {} : { fontStyle })
  }))
  const chrome: ReadonlyArray<readonly [string, string]> = [
    ['editor.background', palette.background],
    ['editor.foreground', palette.foreground],
    ['editorGutter.background', palette.background],
    ['minimap.background', palette.background],
    ['editorLineNumber.foreground', palette.lineNumber],
    ['editorLineNumber.activeForeground', palette.activeLineNumber],
    ['editor.selectionBackground', palette.selection],
    ['editor.lineHighlightBackground', palette.lineHighlight],
    ['editorCursor.foreground', palette.cursor]
  ]
  const colors: editor.IColors = Object.fromEntries(chrome.filter(([, value]) => HEX_COLOR.test(value)))
  return { base: scheme === 'dark' ? 'vs-dark' : 'vs', inherit: true, rules, colors }
}

/**
 * The palette as the page's stylesheet resolves it now, for the active `data-theme`.
 *
 * @param {{ root: HTMLElement }} options - The element the theme variables are set on (the document element).
 * @returns {CodePalette} Each role's value, trimmed; empty when the variable is missing.
 */
export function readCodePalette({ root }: { readonly root: HTMLElement }): CodePalette {
  const style: CSSStyleDeclaration = getComputedStyle(root)
  const entries: Array<readonly [string, string]> = Object.entries(CODE_PALETTE_VARIABLES).map(([role, variable]) => [role, style.getPropertyValue(variable).trim()])
  return Object.fromEntries(entries) as unknown as CodePalette
}

/** The app's colour scheme now. Same rule as tokens.css: `data-theme="dark"` is dark, anything else light. */
export function colorSchemeOf({ root }: { readonly root: HTMLElement }): ColorScheme {
  return root.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'
}
