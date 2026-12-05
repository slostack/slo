/**
 * Language names are the editor engine's language ids (Monaco's `languages.register` ids). The table covers the
 * common files of a coding session; it follows the extensions and file names monaco-editor 0.57.0 registers. A
 * file it does not know opens as plain text.
 */
const LANGUAGE_BY_EXTENSION: ReadonlyMap<string, string> = new Map(Object.entries({
  ts: 'typescript', tsx: 'typescript', mts: 'typescript', cts: 'typescript',
  js: 'javascript', jsx: 'javascript', mjs: 'javascript', cjs: 'javascript',
  json: 'json', jsonc: 'json', css: 'css', scss: 'scss', less: 'less',
  html: 'html', htm: 'html', xml: 'xml', svg: 'xml', md: 'markdown', markdown: 'markdown', mdx: 'mdx',
  yaml: 'yaml', yml: 'yaml', toml: 'ini', ini: 'ini', cfg: 'ini', properties: 'ini',
  py: 'python', pyi: 'python', rb: 'ruby', go: 'go', rs: 'rust', java: 'java', kt: 'kotlin', kts: 'kotlin',
  swift: 'swift', c: 'c', h: 'c', cpp: 'cpp', cc: 'cpp', cxx: 'cpp', hpp: 'cpp', hh: 'cpp', cs: 'csharp',
  php: 'php', lua: 'lua', r: 'r', scala: 'scala', dart: 'dart', ex: 'elixir', exs: 'elixir', clj: 'clojure',
  sh: 'shell', bash: 'shell', zsh: 'shell', ps1: 'powershell', bat: 'bat', cmd: 'bat',
  sql: 'sql', graphql: 'graphql', gql: 'graphql', proto: 'proto', tf: 'hcl', hcl: 'hcl', dockerfile: 'dockerfile'
}))

/** Whole file names (lower case) that say more than their extension. Maps, so `x.constructor` finds nothing. */
const LANGUAGE_BY_FILE_NAME: ReadonlyMap<string, string> = new Map(Object.entries({
  dockerfile: 'dockerfile',
  gemfile: 'ruby',
  rakefile: 'ruby',
  '.editorconfig': 'ini',
  '.gitconfig': 'ini',
  '.gitattributes': 'ini'
}))

/**
 * The language of a file, from its path.
 *
 * @param {{ path: string }} options - A posix path; only its last segment is read.
 * @returns {string | null} A Monaco language id, or null for plain text.
 */
export function languageNameOf({ path }: { readonly path: string }): string | null {
  const fileName: string = path.slice(path.lastIndexOf('/') + 1).toLowerCase()
  const byFileName: string | undefined = LANGUAGE_BY_FILE_NAME.get(fileName) ?? (fileName.startsWith('dockerfile.') ? 'dockerfile' : undefined)
  if (byFileName !== undefined) return byFileName
  const dotIndex: number = fileName.lastIndexOf('.')
  if (dotIndex <= 0) return null
  return LANGUAGE_BY_EXTENSION.get(fileName.slice(dotIndex + 1)) ?? null
}

// 114.b.E
const PLAIN_TEXT_LABEL: string = 'Plain Text'

/** How the status bar names each language id of {@link LANGUAGE_BY_EXTENSION} (VS Code's names). */
const LANGUAGE_LABEL_BY_NAME: ReadonlyMap<string, string> = new Map(Object.entries({
  typescript: 'TypeScript', javascript: 'JavaScript', json: 'JSON', css: 'CSS', scss: 'SCSS', less: 'Less',
  html: 'HTML', xml: 'XML', markdown: 'Markdown', mdx: 'MDX', yaml: 'YAML', ini: 'Ini', python: 'Python', ruby: 'Ruby',
  go: 'Go', rust: 'Rust', java: 'Java', kotlin: 'Kotlin', swift: 'Swift', c: 'C', cpp: 'C++', csharp: 'C#', php: 'PHP',
  lua: 'Lua', r: 'R', scala: 'Scala', dart: 'Dart', elixir: 'Elixir', clojure: 'Clojure', shell: 'Shell Script',
  powershell: 'PowerShell', bat: 'Batch', sql: 'SQL', graphql: 'GraphQL', proto: 'Protocol Buffers', hcl: 'HCL',
  dockerfile: 'Dockerfile'
}))

/**
 * The language of a file as the status bar names it.
 *
 * @param {{ path: string }} options - A posix path; only its last segment is read.
 * @returns {string} The language's display name; `Plain Text` for a file the editor does not colour.
 */
export function languageLabelOf({ path }: { readonly path: string }): string {
  const languageName: string | null = languageNameOf({ path })
  return languageName === null ? PLAIN_TEXT_LABEL : (LANGUAGE_LABEL_BY_NAME.get(languageName) ?? languageName)
}
