// @vitest-environment jsdom
import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import { ChatView } from '../src/renderer/src/chat/chatView'
import type { AssistantChatTurn } from '../src/renderer/src/chat/chatTranscript'
import {
  DiagramRenderer,
  MAX_DIAGRAM_SOURCE_CHARS,
  type DiagramColorScheme,
  type MermaidApi
} from '../src/renderer/src/markdown/diagramRenderer'
import { isScopedSelectorText } from '../src/renderer/src/markdown/measuringStyles'
import { renderMarkdown } from '../src/renderer/src/markdown/renderMarkdown'

/**
 * Mermaid diagrams (113.a.2.10 §3, §5, §6 A1-A3 and A9). The real mermaid module parses, lays out and
 * serializes every source here. jsdom has no SVG text layout, so the two measuring methods mermaid calls
 * get fixed sizes for this file. Nothing else about mermaid is replaced.
 */

const FLOWCHART_SOURCE: string = 'graph TD\n  A[Start] --> B[End]'
const OTHER_FLOWCHART_SOURCE: string = 'graph TD\n  C[Left] --> D[Right]'
/** Mermaid rejects this: the label bracket is never closed. Its first error line is "Parse error on line 3:". */
const INVALID_SOURCE: string = 'graph TD\n  A[Start --> B'
const DRAW_TIMEOUT_MS: number = 10_000
const CHARACTER_WIDTH_PX: number = 8
const LINE_HEIGHT_PX: number = 16
const SVG_IMAGE_PREFIX: string = 'data:image/svg+xml;base64,'

const LIGHT_SCHEME: () => DiagramColorScheme = (): DiagramColorScheme => 'light'
/** The cache limit the eviction test injects. Real renders take about 50 ms each, so the default would be slow. */
const TEST_OUTCOME_CACHE_LIMIT: number = 2

function mermaidFenceOf({ source }: { readonly source: string }): string {
  return '```mermaid\n' + source + '\n```\n'
}

/** The source mermaid receives from a fence: markdown-it keeps the newline that closes the body. */
function fenceBodyOf({ source }: { readonly source: string }): string {
  return source + '\n'
}

/** Renders Markdown through the real pipeline, so each mermaid fence becomes a slot exactly as in the chat. */
function answerRootOf({ markdown }: { readonly markdown: string }): HTMLElement {
  const root: HTMLDivElement = document.createElement('div')
  root.innerHTML = renderMarkdown({ source: markdown })
  return root
}

function slotOf({ root }: { readonly root: ParentNode }): HTMLElement {
  return root.querySelector<HTMLElement>('figure.diagram')!
}

function stateOf({ slot }: { readonly slot: HTMLElement }): string | null {
  return slot.getAttribute('data-diagram-state')
}

/** The state of every slot under `root`, in document order. */
function statesOf({ root }: { readonly root: ParentNode }): (string | null)[] {
  return Array.from(root.querySelectorAll<HTMLElement>('figure.diagram'), (slot: HTMLElement): string | null => stateOf({ slot }))
}

/** The `src` of the drawn image in a slot, or an empty string when nothing is drawn. */
function imageSourceOf({ slot }: { readonly slot: HTMLElement }): string {
  return slot.querySelector('.diagram__canvas img.diagram__image')?.getAttribute('src') ?? ''
}

function svgOf({ imageSource }: { readonly imageSource: string }): string {
  const base64: string = imageSource.slice(SVG_IMAGE_PREFIX.length)
  return new TextDecoder().decode(Uint8Array.from(atob(base64), (character: string): number => character.charCodeAt(0)))
}

/** Waits until no slot under `root` is still pending. The bound covers mermaid's first load. */
async function waitUntilSettled({ root }: { readonly root: ParentNode }): Promise<void> {
  await vi.waitFor(
    (): void => {
      expect(root.querySelector('[data-diagram-state="pending"]')).toBeNull()
    },
    { timeout: DRAW_TIMEOUT_MS }
  )
}

function attributeNamesOf({ root }: { readonly root: ParentNode }): string[] {
  return Array.from(root.querySelectorAll('*')).flatMap((element: Element): string[] =>
    Array.from(element.attributes, (attribute: Attr): string => attribute.name)
  )
}

async function loadRealMermaid(): Promise<MermaidApi> {
  return (await import('mermaid')).default
}

/**
 * Wraps the real mermaid module and records what the renderer asked of it: loads, initializations (with
 * the theme), render calls in order, and the most renders running at once.
 */
class RecordingMermaid {
  loadCount: number = 0
  readonly renderedSources: string[] = []
  readonly initializedThemes: (string | undefined)[] = []
  peakConcurrentRenders: number = 0
  private runningRenders: number = 0

  readonly loadMermaid = async (): Promise<MermaidApi> => {
    this.loadCount += 1
    const mermaid: MermaidApi = await loadRealMermaid()
    return {
      initialize: (config): void => {
        this.initializedThemes.push(config.theme)
        mermaid.initialize(config)
      },
      render: async (renderId: string, source: string, container: Element): Promise<{ readonly svg: string }> => {
        this.renderedSources.push(source)
        this.runningRenders += 1
        this.peakConcurrentRenders = Math.max(this.peakConcurrentRenders, this.runningRenders)
        try {
          return await mermaid.render(renderId, source, container)
        } finally {
          this.runningRenders -= 1
        }
      }
    }
  }
}

interface MeasurableSvgPrototype {
  getBBox?: (this: SVGElement) => { readonly x: number; readonly y: number; readonly width: number; readonly height: number }
  getComputedTextLength?: (this: SVGElement) => number
}

/**
 * jsdom has no SVG text layout. Mermaid sizes its labels with these two methods, so fixed sizes let the real
 * module lay out and serialize its SVG. The returned function restores the originals.
 */
function installSvgMeasurementShims(): () => void {
  const prototype: MeasurableSvgPrototype = SVGElement.prototype as unknown as MeasurableSvgPrototype
  const previousGetBBox: MeasurableSvgPrototype['getBBox'] = prototype.getBBox
  const previousGetComputedTextLength: MeasurableSvgPrototype['getComputedTextLength'] = prototype.getComputedTextLength
  prototype.getComputedTextLength = function (this: SVGElement): number {
    return (this.textContent ?? '').length * CHARACTER_WIDTH_PX
  }
  prototype.getBBox = function (this: SVGElement): { x: number; y: number; width: number; height: number } {
    return { x: 0, y: 0, width: (this.textContent ?? '').length * CHARACTER_WIDTH_PX, height: LINE_HEIGHT_PX }
  }
  return (): void => {
    prototype.getBBox = previousGetBBox
    prototype.getComputedTextLength = previousGetComputedTextLength
  }
}

describe('DiagramRenderer', (): void => {
  let restoreMeasurement: () => void = (): void => undefined

  beforeAll((): void => {
    restoreMeasurement = installSvgMeasurementShims()
  })

  afterAll((): void => {
    restoreMeasurement()
  })

  it('draws a closed mermaid fence as a data: SVG image in its slot when hydrated', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    const slot: HTMLElement = slotOf({ root })
    const imageSource: string = imageSourceOf({ slot })
    expect(stateOf({ slot })).toBe('drawn')
    expect(imageSource.startsWith(SVG_IMAGE_PREFIX)).toBe(true)
    expect(svgOf({ imageSource })).toContain('<svg')
    expect(slot.querySelector('img.diagram__image')?.getAttribute('alt')).toBe('Diagram')
    expect(slot.querySelector('.diagram__source')).not.toBeNull()
  })

  it('adds no svg, script, style or event handler to the chat DOM for a drawn diagram', async (): Promise<void> => {
    const bodyChildCountBefore: number = document.body.children.length
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(stateOf({ slot: slotOf({ root }) })).toBe('drawn')
    expect(root.querySelector('svg, script, style')).toBeNull()
    expect(attributeNamesOf({ root }).filter((name: string): boolean => name.startsWith('on'))).toEqual([])
    expect(document.body.children.length).toBe(bodyChildCountBefore)
  })

  it('keeps the code card and shows the first error line when the mermaid source is invalid', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: INVALID_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    const slot: HTMLElement = slotOf({ root })
    expect(stateOf({ slot })).toBe('failed')
    expect(slot.querySelector('.diagram__source')?.textContent).toContain('A[Start --> B')
    expect(slot.querySelector('.diagram__error')?.textContent).toMatch(/^Diagram could not be drawn: Parse error on line \d+:$/)
    expect(slot.querySelector('img')).toBeNull()
  })

  it('leaves no mermaid element in the document after a failed render', async (): Promise<void> => {
    const bodyChildCountBefore: number = document.body.children.length
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: INVALID_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(document.body.children.length).toBe(bodyChildCountBefore)
    expect(document.querySelector('[id^="dslo-diagram"]')).toBeNull()
  })

  it('does not load mermaid until a mermaid slot is hydrated', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })

    renderer.hydrate({ root: answerRootOf({ markdown: '```ts\nconst answer = 42\n```\n' }) })
    expect(recorder.loadCount).toBe(0)

    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })
    renderer.hydrate({ root })
    await waitUntilSettled({ root })
    expect(recorder.loadCount).toBe(1)
  })

  it('fills a re-rendered slot with an already drawn source from cache without drawing it again', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const firstRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })
    renderer.hydrate({ root: firstRoot })
    await waitUntilSettled({ root: firstRoot })

    const rerenderedRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })
    renderer.hydrate({ root: rerenderedRoot })

    expect(stateOf({ slot: slotOf({ root: rerenderedRoot }) })).toBe('drawn')
    expect(imageSourceOf({ slot: slotOf({ root: rerenderedRoot }) })).toBe(imageSourceOf({ slot: slotOf({ root: firstRoot }) }))
    expect(recorder.renderedSources).toEqual([fenceBodyOf({ source: FLOWCHART_SOURCE })])
  })

  it('shares one in-flight render between two slots with the same source', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const firstRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })
    const secondRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })

    renderer.hydrate({ root: firstRoot })
    renderer.hydrate({ root: secondRoot })
    await waitUntilSettled({ root: firstRoot })
    await waitUntilSettled({ root: secondRoot })

    expect(stateOf({ slot: slotOf({ root: firstRoot }) })).toBe('drawn')
    expect(stateOf({ slot: slotOf({ root: secondRoot }) })).toBe('drawn')
    expect(recorder.renderedSources).toEqual([fenceBodyOf({ source: FLOWCHART_SOURCE })])
  })

  it('does not draw a failed source again when its slot is re-rendered', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const firstRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: INVALID_SOURCE }) })
    renderer.hydrate({ root: firstRoot })
    await waitUntilSettled({ root: firstRoot })

    const rerenderedRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: INVALID_SOURCE }) })
    renderer.hydrate({ root: rerenderedRoot })

    expect(stateOf({ slot: slotOf({ root: rerenderedRoot }) })).toBe('failed')
    expect(recorder.renderedSources).toEqual([fenceBodyOf({ source: INVALID_SOURCE })])
  })

  it('ignores a slot whose key matches no registered source and keeps its code card', (): void => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const root: HTMLElement = document.createElement('div')
    root.innerHTML =
      '<figure class="diagram" data-diagram-key="0123456789abcdef"><div class="diagram__canvas"></div>' +
      '<div class="diagram__source">code</div></figure>'

    renderer.hydrate({ root })

    expect(stateOf({ slot: slotOf({ root }) })).toBeNull()
    expect(slotOf({ root }).querySelector('.diagram__source')?.textContent).toBe('code')
    expect(recorder.loadCount).toBe(0)
    expect(recorder.renderedSources).toEqual([])
  })

  it('skips a source over the size limit, keeps its code card and shows a note instead of drawing', (): void => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const oversizedSource: string = 'graph TD\n' + '  A --> B\n'.repeat(5_000)
    expect(oversizedSource.length).toBeGreaterThan(MAX_DIAGRAM_SOURCE_CHARS)
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: oversizedSource }) })

    renderer.hydrate({ root })

    const slot: HTMLElement = slotOf({ root })
    expect(stateOf({ slot })).toBe('skipped')
    expect(slot.querySelector('.diagram__note')?.textContent).toContain('over 50,000 characters')
    expect(slot.querySelector('.diagram__source')).not.toBeNull()
    expect(recorder.loadCount).toBe(0)
    expect(recorder.renderedSources).toEqual([])
  })

  it('re-initializes mermaid and draws the same source again when the color scheme changes', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    let colorScheme: DiagramColorScheme = 'light'
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: recorder.loadMermaid,
      colorScheme: (): DiagramColorScheme => colorScheme
    })
    const lightRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })
    renderer.hydrate({ root: lightRoot })
    await waitUntilSettled({ root: lightRoot })

    colorScheme = 'dark'
    const darkRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })
    renderer.hydrate({ root: darkRoot })
    expect(stateOf({ slot: slotOf({ root: darkRoot }) })).toBe('pending')
    await waitUntilSettled({ root: darkRoot })

    expect(stateOf({ slot: slotOf({ root: darkRoot }) })).toBe('drawn')
    expect(recorder.initializedThemes).toEqual(['default', 'dark'])
    expect(recorder.renderedSources).toEqual([fenceBodyOf({ source: FLOWCHART_SOURCE }), fenceBodyOf({ source: FLOWCHART_SOURCE })])
    expect(imageSourceOf({ slot: slotOf({ root: darkRoot }) })).not.toBe(imageSourceOf({ slot: slotOf({ root: lightRoot }) }))
  })

  it('draws one diagram at a time, because mermaid keeps shared state between renders', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({ loadMermaid: recorder.loadMermaid, colorScheme: LIGHT_SCHEME })
    const root: HTMLElement = answerRootOf({
      markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) + mermaidFenceOf({ source: OTHER_FLOWCHART_SOURCE })
    })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(recorder.peakConcurrentRenders).toBe(1)
    expect(recorder.renderedSources).toEqual([
      fenceBodyOf({ source: FLOWCHART_SOURCE }),
      fenceBodyOf({ source: OTHER_FLOWCHART_SOURCE })
    ])
    expect(statesOf({ root })).toEqual(['drawn', 'drawn'])
  })

  it('forgets the oldest drawn diagram past the cache limit and draws it again', async (): Promise<void> => {
    const recorder: RecordingMermaid = new RecordingMermaid()
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: recorder.loadMermaid,
      colorScheme: LIGHT_SCHEME,
      outcomeCacheLimit: TEST_OUTCOME_CACHE_LIMIT
    })
    const sourceAt = (index: number): string => `graph TD\n  A${index}[Node ${index}] --> B${index}`
    const newestIndex: number = TEST_OUTCOME_CACHE_LIMIT

    for (let index: number = 0; index <= newestIndex; index += 1) {
      const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: sourceAt(index) }) })
      renderer.hydrate({ root })
      await waitUntilSettled({ root })
    }
    expect(recorder.renderedSources).toHaveLength(newestIndex + 1)

    const newestRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: sourceAt(newestIndex) }) })
    renderer.hydrate({ root: newestRoot })
    expect(stateOf({ slot: slotOf({ root: newestRoot }) })).toBe('drawn')
    expect(recorder.renderedSources).toHaveLength(newestIndex + 1)

    const oldestRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: sourceAt(0) }) })
    renderer.hydrate({ root: oldestRoot })
    await waitUntilSettled({ root: oldestRoot })
    expect(recorder.renderedSources).toHaveLength(newestIndex + 2)
  })
})

/** A stand-in for mermaid that answers with a fixed SVG, for behaviour the real module cannot show in jsdom. */
const SCRIPTED_SVG_WIDTH: number = 120
const SCRIPTED_SVG_HEIGHT: number = 40

function scriptedSvg({ renderId, css }: { readonly renderId: string; readonly css: string }): string {
  return `<svg id="${renderId}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${SCRIPTED_SVG_WIDTH} ${SCRIPTED_SVG_HEIGHT}"><style>${css}</style></svg>`
}

function scriptedMermaid({
  render
}: {
  readonly render: (renderId: string, source: string, container: Element) => Promise<{ readonly svg: string }>
}): () => Promise<MermaidApi> {
  return async (): Promise<MermaidApi> => ({ initialize: (): void => undefined, render })
}

describe('DiagramRenderer image size', (): void => {
  it('WHEN a diagram is drawn THEN its image carries the diagram width and height, so it is not stretched to the column', async (): Promise<void> => {
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: scriptedMermaid({ render: async (renderId: string) => ({ svg: scriptedSvg({ renderId, css: '' }) }) }),
      colorScheme: LIGHT_SCHEME
    })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    const image: HTMLImageElement = slotOf({ root }).querySelector<HTMLImageElement>('img.diagram__image')!
    expect(image.getAttribute('width')).toBe(String(SCRIPTED_SVG_WIDTH))
    expect(image.getAttribute('height')).toBe(String(SCRIPTED_SVG_HEIGHT))
  })
})

describe('DiagramRenderer colour scheme', (): void => {
  afterAll((): void => {
    document.documentElement.removeAttribute('data-theme')
  })

  it.each<{ readonly appTheme: string | null; readonly mermaidTheme: string }>([
    { appTheme: 'dark', mermaidTheme: 'dark' },
    { appTheme: null, mermaidTheme: 'default' }
  ])('WHEN the app theme attribute is $appTheme THEN mermaid draws with its $mermaidTheme theme', async ({ appTheme, mermaidTheme }): Promise<void> => {
    if (appTheme === null) document.documentElement.removeAttribute('data-theme')
    else document.documentElement.setAttribute('data-theme', appTheme)
    const initializedThemes: (string | undefined)[] = []
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: async (): Promise<MermaidApi> => ({
        initialize: (config): void => void initializedThemes.push(config.theme),
        render: async (renderId: string) => ({ svg: scriptedSvg({ renderId, css: '' }) })
      })
    })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(initializedThemes).toEqual([mermaidTheme])
  })
})

describe('DiagramRenderer render timeout', (): void => {
  const TEST_RENDER_TIMEOUT_MS: number = 30

  it('WHEN a render never finishes THEN its slot fails after the timeout and the next diagram is still drawn', async (): Promise<void> => {
    const bodyChildCountBefore: number = document.body.children.length
    const hungSource: string = fenceBodyOf({ source: FLOWCHART_SOURCE })
    const renderIds: string[] = []
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: scriptedMermaid({
        render: (renderId: string, source: string) => {
          renderIds.push(renderId)
          if (source === hungSource) return new Promise<{ readonly svg: string }>((): void => undefined)
          return Promise.resolve({ svg: scriptedSvg({ renderId, css: '' }) })
        }
      }),
      colorScheme: LIGHT_SCHEME,
      renderTimeoutMs: TEST_RENDER_TIMEOUT_MS
    })
    const root: HTMLElement = answerRootOf({
      markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) + mermaidFenceOf({ source: OTHER_FLOWCHART_SOURCE })
    })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(statesOf({ root })).toEqual(['failed', 'drawn'])
    expect(root.querySelector('.diagram__error')?.textContent).toBe('Diagram could not be drawn: drawing took longer than 0.03 seconds.')
    expect(document.body.children.length).toBe(bodyChildCountBefore)
    // The abandoned render may still hold its element id, so the next render gets another one.
    expect(new Set(renderIds).size).toBe(2)
  })

  it('WHEN mermaid answers with markup that is not well-formed XML THEN the slot fails and keeps its code card', async (): Promise<void> => {
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: scriptedMermaid({
        render: async () => ({ svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><text>a&nbsp;b<br></text></svg>' })
      }),
      colorScheme: LIGHT_SCHEME
    })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: 'graph TD\n  Bad[Markup] --> Xml[Image]' }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    const slot: HTMLElement = slotOf({ root })
    expect(stateOf({ slot })).toBe('failed')
    expect(slot.querySelector('img')).toBeNull()
    expect(slot.querySelector('.diagram__error')?.textContent).toBe('Diagram could not be drawn: the drawing is not a valid image.')
    expect(slot.querySelector('.diagram__source')).not.toBeNull()
  })

  it('WHEN loading mermaid fails once THEN a later diagram loads it again and is drawn', async (): Promise<void> => {
    let loadCount: number = 0
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: async (): Promise<MermaidApi> => {
        loadCount += 1
        if (loadCount === 1) throw new Error('chunk failed to load')
        return { initialize: (): void => undefined, render: async (renderId: string) => ({ svg: scriptedSvg({ renderId, css: '' }) }) }
      },
      colorScheme: LIGHT_SCHEME
    })
    const failedRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })
    renderer.hydrate({ root: failedRoot })
    await waitUntilSettled({ root: failedRoot })

    const laterRoot: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: OTHER_FLOWCHART_SOURCE }) })
    renderer.hydrate({ root: laterRoot })
    await waitUntilSettled({ root: laterRoot })

    expect(stateOf({ slot: slotOf({ root: failedRoot }) })).toBe('failed')
    expect(stateOf({ slot: slotOf({ root: laterRoot }) })).toBe('drawn')
  })
})

describe('DiagramRenderer measuring styles under the strict CSP', (): void => {
  const FLOWCHART_CSS: string = '#slo-diagram{font-size:16px;}'

  /** Records renders and style adoptions in the order they happen. */
  function recordingRenderer({ cssBySource }: { readonly cssBySource: (source: string) => string }): {
    readonly renderer: DiagramRenderer
    readonly steps: string[]
  } {
    const steps: string[] = []
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: scriptedMermaid({
        render: async (renderId: string, source: string) => {
          steps.push(`render ${source.trim().split('\n')[1].trim()}`)
          return { svg: scriptedSvg({ renderId, css: cssBySource(source) }) }
        }
      }),
      colorScheme: LIGHT_SCHEME,
      measuringStyles: {
        adoptCss: ({ css }: { readonly css: string }): void => void steps.push(`adopt ${css}`),
        whileStyleAttributesApply: <TResult>({ render }: { readonly render: () => Promise<TResult> }): Promise<TResult> => render()
      }
    })
    return { renderer, steps }
  }

  it('WHEN mermaid measured without its own CSS on the page THEN the CSS is adopted and the diagram is measured again', async (): Promise<void> => {
    const { renderer, steps } = recordingRenderer({ cssBySource: (): string => FLOWCHART_CSS })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(steps).toEqual(['render A[Start] --> B[End]', `adopt ${FLOWCHART_CSS}`, 'render A[Start] --> B[End]'])
    expect(stateOf({ slot: slotOf({ root }) })).toBe('drawn')
  })

  it('WHEN the next diagram uses the CSS already on the page THEN it is measured once', async (): Promise<void> => {
    const { renderer, steps } = recordingRenderer({ cssBySource: (): string => FLOWCHART_CSS })
    const root: HTMLElement = answerRootOf({
      markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) + mermaidFenceOf({ source: OTHER_FLOWCHART_SOURCE })
    })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(steps).toEqual([
      'render A[Start] --> B[End]',
      `adopt ${FLOWCHART_CSS}`,
      'render A[Start] --> B[End]',
      'render C[Left] --> D[Right]'
    ])
  })

  it('WHEN the platform cannot adopt CSS THEN each diagram is measured once', async (): Promise<void> => {
    const sources: string[] = []
    const renderer: DiagramRenderer = new DiagramRenderer({
      loadMermaid: scriptedMermaid({
        render: async (renderId: string, source: string) => {
          sources.push(source)
          return { svg: scriptedSvg({ renderId, css: FLOWCHART_CSS }) }
        }
      }),
      colorScheme: LIGHT_SCHEME,
      measuringStyles: null
    })
    const root: HTMLElement = answerRootOf({ markdown: mermaidFenceOf({ source: FLOWCHART_SOURCE }) })

    renderer.hydrate({ root })
    await waitUntilSettled({ root })

    expect(sources).toHaveLength(1)
  })

  it.each<{ readonly selectorText: string; readonly isScoped: boolean }>([
    { selectorText: '#slo-diagram', isScoped: true },
    { selectorText: '#slo-diagram .node rect, #slo-diagram .label', isScoped: true },
    { selectorText: 'body', isScoped: false },
    { selectorText: '#slo-diagram .node, body', isScoped: false },
    { selectorText: '#slo-diagram-other .node', isScoped: false },
    { selectorText: ':root', isScoped: false }
  ])('WHEN a CSS rule selects "$selectorText" THEN it is kept for measuring: $isScoped', ({ selectorText, isScoped }): void => {
    expect(isScopedSelectorText({ selectorText, scopeSelector: '#slo-diagram' })).toBe(isScoped)
  })
})

describe('ChatView mermaid answers', (): void => {
  let restoreMeasurement: () => void = (): void => undefined

  beforeAll((): void => {
    restoreMeasurement = installSvgMeasurementShims()
  })

  afterAll((): void => {
    restoreMeasurement()
  })

  it('draws a mermaid answer in the transcript after each render and fills it from cache on a re-render', async (): Promise<void> => {
    const view: ChatView = new ChatView()
    const turn: AssistantChatTurn = {
      kind: 'assistant',
      key: 'turn:diagram',
      turnId: 'diagram',
      state: 'completed',
      failureMessage: null,
      blocks: [{ kind: 'answer', key: 'answer:diagram', iteration: 1, text: mermaidFenceOf({ source: FLOWCHART_SOURCE }) }]
    }

    view.render({ session: null, entries: [turn], notice: null })
    await waitUntilSettled({ root: view.element })
    expect(stateOf({ slot: slotOf({ root: view.element }) })).toBe('drawn')

    view.render({ session: null, entries: [turn], notice: null })
    expect(stateOf({ slot: slotOf({ root: view.element }) })).toBe('drawn')
  })

  const TRANSCRIPT_HEIGHT_BEFORE_DRAW_PX: number = 1_000
  const TRANSCRIPT_HEIGHT_AFTER_DRAW_PX: number = 1_400

  /** jsdom lays nothing out, so the transcript reports a height that grows once the diagram is drawn. */
  function viewWithGrowingTranscript(): { readonly view: ChatView; readonly transcript: HTMLElement } {
    const view: ChatView = new ChatView()
    const transcript: HTMLElement = view.element.querySelector<HTMLElement>('.transcript')!
    Object.defineProperty(transcript, 'clientHeight', { value: 400 })
    Object.defineProperty(transcript, 'scrollTop', { value: 0, writable: true })
    Object.defineProperty(transcript, 'scrollHeight', {
      get: (): number =>
        transcript.querySelector('[data-diagram-state="drawn"]') === null ? TRANSCRIPT_HEIGHT_BEFORE_DRAW_PX : TRANSCRIPT_HEIGHT_AFTER_DRAW_PX
    })
    return { view, transcript }
  }

  function diagramTurn({ source }: { readonly source: string }): AssistantChatTurn {
    return {
      kind: 'assistant',
      key: 'turn:late-diagram',
      turnId: 'late-diagram',
      state: 'completed',
      failureMessage: null,
      blocks: [{ kind: 'answer', key: 'answer:late-diagram', iteration: 1, text: mermaidFenceOf({ source }) }]
    }
  }

  it.each<{ readonly selector: string }>([{ selector: 'button[data-action="diagram-expand"]' }, { selector: 'img.diagram__image' }])(
    'WHEN $selector of a drawn diagram is clicked THEN the diagram opens enlarged over the window',
    async ({ selector }): Promise<void> => {
      const view: ChatView = new ChatView()
      view.render({ session: null, entries: [diagramTurn({ source: 'graph TD\n  Small[Hard] --> Large[Clear]' })], notice: null })
      await waitUntilSettled({ root: view.element })
      const slot: HTMLElement = slotOf({ root: view.element })

      slot.querySelector<HTMLElement>(selector)!.click()

      const enlarged: HTMLImageElement | null = document.querySelector<HTMLImageElement>('.diagram-viewer img.diagram-viewer__image')
      expect(enlarged?.getAttribute('src')).toBe(imageSourceOf({ slot }))
      view.dispose()
      expect(document.querySelector('.diagram-viewer')).toBeNull()
    }
  )

  it('WHEN a diagram is drawn after the render and the transcript was at its tail THEN the transcript stays at its tail', async (): Promise<void> => {
    const { view, transcript } = viewWithGrowingTranscript()

    view.render({ session: null, entries: [diagramTurn({ source: 'graph TD\n  Tail[Stays] --> End[Here]' })], notice: null })
    transcript.scrollTop = TRANSCRIPT_HEIGHT_BEFORE_DRAW_PX - transcript.clientHeight
    await waitUntilSettled({ root: view.element })

    expect(transcript.scrollTop).toBe(TRANSCRIPT_HEIGHT_AFTER_DRAW_PX)
  })

  it('WHEN a diagram is drawn after the user scrolled up THEN the transcript stays where the user left it', async (): Promise<void> => {
    const { view, transcript } = viewWithGrowingTranscript()

    view.render({ session: null, entries: [diagramTurn({ source: 'graph TD\n  Up[Scrolled] --> Away[Reader]' })], notice: null })
    transcript.scrollTop = 100
    await waitUntilSettled({ root: view.element })

    expect(transcript.scrollTop).toBe(100)
  })
})
