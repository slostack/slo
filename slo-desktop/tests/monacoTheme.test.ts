import { describe, expect, it } from 'vitest'
import { monacoThemeOf, type CodePalette, type MonacoThemeData } from '../src/renderer/src/editor/monaco/monacoTheme'

/**
 * 114.a.4 PR 2: Monaco's token colours follow the app's highlight.js colours (tokens.css). Shiki was dropped
 * (RESEARCH.md, S1a), so each Monaco token type is mapped onto the palette role its highlight.js class uses.
 */

const DARK_PALETTE: CodePalette = {
  foreground: '#ecedef',
  comment: '#a3a9b5',
  keyword: '#cab8ed',
  string: '#7fc9a8',
  title: '#ffe36e',
  type: '#a3c6d8',
  number: '#ffd17a',
  invalid: '#ff98a3',
  background: '#1b202b',
  lineNumber: '#707887',
  activeLineNumber: '#a3a9b5',
  selection: '#343523',
  lineHighlight: '#202633',
  cursor: '#ffe36e'
}

function foregroundOf({ theme, token }: { readonly theme: MonacoThemeData; readonly token: string }): string | undefined {
  return theme.rules.find((rule) => rule.token === token)?.foreground
}

describe('monacoThemeOf', () => {
  it('builds on vs-dark for the dark scheme and on vs for the light one', () => {
    expect(monacoThemeOf({ scheme: 'dark', palette: DARK_PALETTE }).base).toBe('vs-dark')
    expect(monacoThemeOf({ scheme: 'light', palette: DARK_PALETTE }).base).toBe('vs')
  })

  it('colours each token type like the highlight.js class with the same meaning', () => {
    const theme: MonacoThemeData = monacoThemeOf({ scheme: 'dark', palette: DARK_PALETTE })

    expect(foregroundOf({ theme, token: 'keyword' })).toBe('cab8ed')
    expect(foregroundOf({ theme, token: 'string' })).toBe('7fc9a8')
    expect(foregroundOf({ theme, token: 'number' })).toBe('ffd17a')
    expect(foregroundOf({ theme, token: 'type' })).toBe('a3c6d8')
    expect(foregroundOf({ theme, token: 'tag' })).toBe('ffe36e')
    expect(foregroundOf({ theme, token: 'string.key.json' })).toBe('ecedef')
    expect(theme.rules.find((rule) => rule.token === 'comment')).toEqual({ token: 'comment', foreground: 'a3a9b5', fontStyle: 'italic' })
  })

  it('takes the editor chrome from the palette', () => {
    const theme: MonacoThemeData = monacoThemeOf({ scheme: 'dark', palette: DARK_PALETTE })

    expect(theme.colors).toMatchObject({
      'editor.background': '#1b202b',
      'editor.foreground': '#ecedef',
      'editor.selectionBackground': '#343523',
      'editorLineNumber.foreground': '#707887',
      'editorCursor.foreground': '#ffe36e'
    })
  })

  it('leaves out a colour that is not a hex value, so the base theme supplies it', () => {
    const theme: MonacoThemeData = monacoThemeOf({ scheme: 'light', palette: { ...DARK_PALETTE, keyword: '', background: 'rgba(0, 0, 0, 0.5)' } })

    expect(theme.rules.some((rule) => rule.token === 'keyword')).toBe(false)
    expect(theme.colors).not.toHaveProperty('editor.background')
  })
})
