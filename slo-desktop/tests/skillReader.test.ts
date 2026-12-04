// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { renderSkillDocument, splitSkillDocument } from '../src/renderer/src/skills/skillReader'

/** 114.b.S: the reader splits a SKILL.md as the skills loader does, then renders the body as sanitized Markdown. */

describe('splitSkillDocument', () => {
  it('reads key: value fields, joins folded lines and drops YAML quotes', () => {
    const { fields, body } = splitSkillDocument({
      text: "---\nname: review\ndescription: Review code\n  before merge.\nwhen_to_use: 'Use when: a PR is ready.'\n---\n\n# Review\n"
    })

    expect(fields).toEqual([
      { key: 'name', value: 'review' },
      { key: 'description', value: 'Review code before merge.' },
      { key: 'when_to_use', value: 'Use when: a PR is ready.' }
    ])
    expect(body).toBe('\n# Review\n')
  })

  it('treats a file without front matter as all body', () => {
    expect(splitSkillDocument({ text: '# Notes\n---\nname: x\n' })).toEqual({ fields: [], body: '# Notes\n---\nname: x\n' })
  })
})

describe('renderSkillDocument', () => {
  it('renders the body as Markdown and shows raw HTML as text, never as elements', () => {
    const reader: HTMLElement = renderSkillDocument({ text: '---\nname: x\n---\n# Title\n\n<img src=x onerror="alert(1)">\n' })

    expect(reader.querySelector('.md h1')?.textContent).toBe('Title')
    expect(reader.querySelector('img')).toBeNull()
    expect(reader.querySelector('.md')?.textContent).toContain('<img src=x onerror="alert(1)">')
    expect(reader.querySelector('.skill-front-matter dd')?.textContent).toBe('x')
  })
})
