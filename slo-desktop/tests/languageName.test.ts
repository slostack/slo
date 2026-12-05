import { describe, expect, it } from 'vitest'
import { languageLabelOf, languageNameOf } from '../src/renderer/src/editor/languageName'

/** 114.a.4 PR 2: the editor picks a file's language (a Monaco language id) from its path. */
describe('languageNameOf', () => {
  it.each([
    ['src/app.ts', 'typescript'],
    ['src/view.tsx', 'typescript'],
    ['scripts/cspSmoke.mjs', 'javascript'],
    ['package.json', 'json'],
    ['slo/src/desktop/helper.py', 'python'],
    ['styles/editor.css', 'css'],
    ['index.html', 'html'],
    ['RESEARCH.md', 'markdown'],
    ['.github/workflows/ci.yml', 'yaml'],
    ['scripts/install.sh', 'shell'],
    ['cmd/main.go', 'go'],
    ['src/lib.rs', 'rust']
  ])('resolves %s by its extension to %s', (path: string, languageName: string) => {
    expect(languageNameOf({ path })).toBe(languageName)
  })

  it('ignores the case of the extension', () => {
    expect(languageNameOf({ path: 'docs/README.MD' })).toBe('markdown')
  })

  it.each([
    ['Dockerfile', 'dockerfile'],
    ['deploy/Dockerfile.dev', 'dockerfile'],
    ['Gemfile', 'ruby'],
    ['.editorconfig', 'ini']
  ])('resolves the well-known file name %s to %s', (path: string, languageName: string) => {
    expect(languageNameOf({ path })).toBe(languageName)
  })

  it.each([['LICENSE'], ['notes/todo.unknownext'], ['src/folder.ts/README'], ['src/odd.constructor']])('returns null (plain text) for %s', (path: string) => {
    expect(languageNameOf({ path })).toBeNull()
  })
})

/** 114.b.E: the status bar names a file's language the way VS Code does. */
describe('languageLabelOf', () => {
  it.each([
    ['src/app.ts', 'TypeScript'],
    ['package.json', 'JSON'],
    ['src/main.cpp', 'C++'],
    ['src/Program.cs', 'C#'],
    ['scripts/install.sh', 'Shell Script'],
    ['Dockerfile', 'Dockerfile'],
    ['LICENSE', 'Plain Text']
  ])('names the language of %s %s', (path: string, label: string) => {
    expect(languageLabelOf({ path })).toBe(label)
  })
})
