import type { MermaidConfig } from 'mermaid'
import { buildElement } from '../dom/buildElement'
import '../styles/diagram.css'
import { createMeasuringStyles, type MeasuringStyles } from './measuringStyles'
import { DIAGRAM_KEY_ATTRIBUTE, diagramSourceFor } from './renderMarkdown'

/**
 * Draws the mermaid slots that renderMarkdown writes (113.a.2.10 §3). A slot is a `figure.diagram` whose
 * `data-diagram-state` records its progress: `pending` while it draws, then `drawn`, `failed` or `skipped`.
 * Only `drawn` hides the code card. The SVG reaches the page as a `data:` image, never as markup.
 */

/** Sources longer than this many characters keep their code card and are not drawn (113.a.2.10 §5). */
export const MAX_DIAGRAM_SOURCE_CHARS: number = 50_000

export type DiagramColorScheme = 'light' | 'dark'

/** The mermaid themes this app uses. Each colour scheme maps to one of them. */
type DiagramTheme = 'default' | 'dark'

const THEME_BY_COLOR_SCHEME: Readonly<Record<DiagramColorScheme, DiagramTheme>> = { light: 'default', dark: 'dark' }

/** The part of the mermaid module this renderer uses. The production loader passes mermaid's default export. */
export interface MermaidApi {
  initialize(config: MermaidConfig): void
  /** Renders `source` inside `container`, which mermaid measures in, and resolves with the SVG markup. */
  render(renderId: string, source: string, container: Element): Promise<{ readonly svg: string }>
}

export interface DiagramRendererOptions {
  /** Loads mermaid. Production imports it on first use, so the chat's startup bundle does not include it. */
  readonly loadMermaid?: () => Promise<MermaidApi>
  /** The current colour scheme. Read on every hydrate, so a theme change applies to the next draw. Defaults to the app theme. */
  readonly colorScheme?: () => DiagramColorScheme
  /** How many drawn or failed outcomes stay in memory. The oldest is dropped first. Defaults to 200. */
  readonly outcomeCacheLimit?: number
  /** How long one mermaid render may take before its slot fails and the next diagram starts. Defaults to 10 s. */
  readonly renderTimeoutMs?: number
  /**
   * Makes mermaid's styles count while it measures under the strict CSP. Null measures once, without them.
   * Defaults to the CSSOM styles where the platform has them.
   */
  readonly measuringStyles?: MeasuringStyles | null
  /**
   * Runs a slot change that happens after `hydrate` returned, when a diagram finishes drawing. The chat passes
   * a function that keeps the transcript at its tail while the slot grows. Defaults to running the change.
   */
  readonly applyLateChange?: (change: () => void) => void
}

/** The size of a drawn diagram in CSS pixels, from its SVG view box. */
interface DiagramSize {
  readonly width: number
  readonly height: number
}

/** What one slot's drawing produced. A failed draw is an outcome, never a thrown error. */
type DiagramOutcome =
  | { readonly kind: 'drawn'; readonly imageSource: string; readonly size: DiagramSize | null }
  | { readonly kind: 'failed'; readonly message: string }
  | { readonly kind: 'skipped' }

const DIAGRAM_STATE_ATTRIBUTE: string = 'data-diagram-state'
const PENDING_STATE: string = 'pending'
const UNFILLED_SLOT_SELECTOR: string = `figure.diagram[${DIAGRAM_KEY_ATTRIBUTE}]:not([${DIAGRAM_STATE_ATTRIBUTE}])`
const CANVAS_SELECTOR: string = '.diagram__canvas'
const DEFAULT_OUTCOME_CACHE_LIMIT: number = 200
const DEFAULT_RENDER_TIMEOUT_MS: number = 10_000
const MILLISECONDS_PER_SECOND: number = 1_000
const SVG_MIME_TYPE: DOMParserSupportedType = 'image/svg+xml'
const MEASURE_CLASS_NAME: string = 'diagram-measure'
const SKIPPED_OUTCOME: DiagramOutcome = { kind: 'skipped' }

/**
 * Draws mermaid diagrams into the chat's slots. Mermaid loads on first use and draws one source at a time.
 * A drawn or failed outcome is cached by source key and theme, so a re-rendered slot is filled without a redraw.
 */
export class DiagramRenderer {
  private readonly loadMermaid: () => Promise<MermaidApi>
  private readonly colorScheme: () => DiagramColorScheme
  private readonly outcomeCacheLimit: number
  private readonly renderTimeoutMs: number
  private readonly measuringStyles: MeasuringStyles | null
  private readonly applyLateChange: (change: () => void) => void
  /** The CSS the page applies for measuring: the CSS of the last diagram measured. */
  private adoptedMeasuringCss: string = ''
  /** Counts renders that timed out. Such a render may still run, so later renders use another element id. */
  private abandonedRenderCount: number = 0
  private mermaidModule: Promise<MermaidApi> | null = null
  /** The theme mermaid was last initialized with. Mermaid keeps one global config, so a theme change re-initializes it. */
  private initializedTheme: DiagramTheme | null = null
  /** The last queued draw. Each draw starts after it, because mermaid keeps shared state between renders. */
  private drawQueue: Promise<void> = Promise.resolve()
  private readonly outcomeByCacheKey: Map<string, DiagramOutcome> = new Map<string, DiagramOutcome>()
  private readonly drawingByCacheKey: Map<string, Promise<DiagramOutcome>> = new Map<string, Promise<DiagramOutcome>>()

  constructor({
    loadMermaid = loadMermaidModule,
    colorScheme = appColorScheme,
    outcomeCacheLimit = DEFAULT_OUTCOME_CACHE_LIMIT,
    renderTimeoutMs = DEFAULT_RENDER_TIMEOUT_MS,
    measuringStyles = createMeasuringStyles(),
    applyLateChange = runChange
  }: DiagramRendererOptions = {}) {
    this.loadMermaid = loadMermaid
    this.colorScheme = colorScheme
    this.outcomeCacheLimit = outcomeCacheLimit
    this.renderTimeoutMs = renderTimeoutMs
    this.measuringStyles = measuringStyles
    this.applyLateChange = applyLateChange
  }

  /**
   * Draws every mermaid slot under `root` that has no state yet. A slot whose outcome is cached is filled at once.
   * A slot whose key has no registered source keeps its code card and is ignored.
   *
   * @param {ParentNode} options.root - The subtree to scan, such as the chat column after it was rebuilt.
   */
  hydrate({ root }: { readonly root: ParentNode }): void {
    const theme: DiagramTheme = THEME_BY_COLOR_SCHEME[this.colorScheme()]
    for (const slot of root.querySelectorAll<HTMLElement>(UNFILLED_SLOT_SELECTOR)) {
      this.hydrateSlot({ slot, theme })
    }
  }

  private hydrateSlot({ slot, theme }: { readonly slot: HTMLElement; readonly theme: DiagramTheme }): void {
    const diagramKey: string = slot.getAttribute(DIAGRAM_KEY_ATTRIBUTE) ?? ''
    const cacheKey: string = cacheKeyOf({ diagramKey, theme })
    const settledOutcome: DiagramOutcome | undefined = this.outcomeByCacheKey.get(cacheKey)
    if (settledOutcome !== undefined) {
      settleSlot({ slot, outcome: settledOutcome })
      return
    }
    const inFlightDrawing: Promise<DiagramOutcome> | undefined = this.drawingByCacheKey.get(cacheKey)
    if (inFlightDrawing !== undefined) {
      this.settleWhenDrawn({ slot, drawing: inFlightDrawing })
      return
    }
    // An unknown or evicted key has no source to draw. The code card stays, and nothing is loaded.
    const source: string | null = diagramSourceFor({ key: diagramKey })
    if (source === null) return
    if (source.length > MAX_DIAGRAM_SOURCE_CHARS) {
      settleSlot({ slot, outcome: SKIPPED_OUTCOME })
      return
    }
    this.settleWhenDrawn({ slot, drawing: this.startDrawing({ cacheKey, source, theme }) })
  }

  /** Marks the slot pending, then settles it with the drawing's outcome when that arrives. */
  private settleWhenDrawn({ slot, drawing }: { readonly slot: HTMLElement; readonly drawing: Promise<DiagramOutcome> }): void {
    slot.setAttribute(DIAGRAM_STATE_ATTRIBUTE, PENDING_STATE)
    void drawing.then((outcome: DiagramOutcome): void => this.applyLateChange((): void => settleSlot({ slot, outcome })))
  }

  private startDrawing({
    cacheKey,
    source,
    theme
  }: {
    readonly cacheKey: string
    readonly source: string
    readonly theme: DiagramTheme
  }): Promise<DiagramOutcome> {
    const drawing: Promise<DiagramOutcome> = this.drawQueue.then((): Promise<DiagramOutcome> => this.drawSource({ source, theme }))
    this.drawQueue = drawing.then((): void => undefined)
    this.drawingByCacheKey.set(cacheKey, drawing)
    // Registered before any slot waits on `drawing`, so a slot that finds no drawing finds its outcome cached.
    void drawing.then((outcome: DiagramOutcome): void => this.cacheOutcome({ cacheKey, outcome }))
    return drawing
  }

  private cacheOutcome({ cacheKey, outcome }: { readonly cacheKey: string; readonly outcome: DiagramOutcome }): void {
    this.drawingByCacheKey.delete(cacheKey)
    this.outcomeByCacheKey.set(cacheKey, outcome)
    if (this.outcomeByCacheKey.size > this.outcomeCacheLimit) this.dropOldestOutcome()
  }

  private dropOldestOutcome(): void {
    // A Map iterates in insertion order, so its first key is the oldest outcome.
    const oldestCacheKey: string | undefined = this.outcomeByCacheKey.keys().next().value
    if (oldestCacheKey !== undefined) this.outcomeByCacheKey.delete(oldestCacheKey)
  }

  /** Never rejects: every failure becomes a `failed` outcome, so the draw queue keeps moving. */
  private async drawSource({ source, theme }: { readonly source: string; readonly theme: DiagramTheme }): Promise<DiagramOutcome> {
    try {
      const mermaid: MermaidApi = await this.loadMermaidForTheme({ theme })
      const svg: string = await this.renderSvg({ mermaid, source })
      return drawnOutcomeOf({ svg })
    } catch (error: unknown) {
      return { kind: 'failed', message: firstLineOf({ error }) }
    }
  }

  /** Loads mermaid once, and initializes it again only when the theme differs from the last initialization. */
  private async loadMermaidForTheme({ theme }: { readonly theme: DiagramTheme }): Promise<MermaidApi> {
    const mermaid: MermaidApi = await this.loadedMermaid()
    if (this.initializedTheme !== theme) {
      mermaid.initialize(mermaidConfigOf({ theme }))
      this.initializedTheme = theme
    }
    return mermaid
  }

  /** A failed load is forgotten, so the next diagram tries again instead of failing for the rest of the session. */
  private loadedMermaid(): Promise<MermaidApi> {
    if (this.mermaidModule !== null) return this.mermaidModule
    const loading: Promise<MermaidApi> = this.loadMermaid()
    this.mermaidModule = loading
    loading.catch((): void => {
      if (this.mermaidModule === loading) this.mermaidModule = null
    })
    return loading
  }

  /**
   * Renders `source` to SVG markup. Mermaid measures inside an element that is attached to the page, so one is
   * appended for the render and removed in `finally`. That also removes whatever mermaid leaves after a failure.
   *
   * Mermaid's CSS is only known once it has rendered. When it differs from the CSS the page applied during that
   * render, the labels were measured without it: the CSS is adopted and the source is rendered once more.
   */
  private async renderSvg({ mermaid, source }: { readonly mermaid: MermaidApi; readonly source: string }): Promise<string> {
    const measureElement: HTMLDivElement = document.createElement('div')
    measureElement.className = MEASURE_CLASS_NAME
    document.body.append(measureElement)
    try {
      const svg: string = await this.renderOnce({ mermaid, source, measureElement })
      if (!this.adoptMeasuringCssOf({ svg })) return svg
      return await this.renderOnce({ mermaid, source, measureElement })
    } finally {
      measureElement.remove()
    }
  }

  /** One mermaid render, bounded by the timeout, with style attributes applied where the platform allows it. */
  private renderOnce({
    mermaid,
    source,
    measureElement
  }: {
    readonly mermaid: MermaidApi
    readonly source: string
    readonly measureElement: Element
  }): Promise<string> {
    const render = (): Promise<string> => this.renderWithinTimeout({ mermaid, source, measureElement })
    if (this.measuringStyles === null) return render()
    return this.measuringStyles.whileStyleAttributesApply({ container: measureElement, render })
  }

  private async renderWithinTimeout({
    mermaid,
    source,
    measureElement
  }: {
    readonly mermaid: MermaidApi
    readonly source: string
    readonly measureElement: Element
  }): Promise<string> {
    const rendering: Promise<{ readonly svg: string }> = mermaid.render(this.renderId(), source, measureElement)
    try {
      return (await settledWithin({ promise: rendering, timeoutMs: this.renderTimeoutMs })).svg
    } catch (error: unknown) {
      if (error instanceof RenderTimeoutError) this.abandonedRenderCount += 1
      throw error
    }
  }

  /** The id of the `<svg>` mermaid builds. It stays the same between renders, so the adopted CSS, which names it, stays valid. */
  private renderId(): string {
    return `slo-diagram-${this.abandonedRenderCount}`
  }

  /** Adopts the CSS of a rendered diagram for measuring. Returns false when the page already applied it, or cannot. */
  private adoptMeasuringCssOf({ svg }: { readonly svg: string }): boolean {
    if (this.measuringStyles === null) return false
    const css: string = cssOf({ svg })
    if (css === this.adoptedMeasuringCss) return false
    this.measuringStyles.adoptCss({ css, scopeSelector: `#${this.renderId()}` })
    this.adoptedMeasuringCss = css
    return true
  }
}

class RenderTimeoutError extends Error {
  constructor({ timeoutMs }: { readonly timeoutMs: number }) {
    super(`drawing took longer than ${timeoutMs / MILLISECONDS_PER_SECOND} seconds.`)
    this.name = 'RenderTimeoutError'
  }
}

/** Resolves or rejects with `promise`, or rejects with a RenderTimeoutError when it takes longer than the timeout. */
function settledWithin<TResult>({ promise, timeoutMs }: { readonly promise: Promise<TResult>; readonly timeoutMs: number }): Promise<TResult> {
  return new Promise<TResult>((resolve: (result: TResult) => void, reject: (error: unknown) => void): void => {
    const timerId: ReturnType<typeof setTimeout> = setTimeout((): void => reject(new RenderTimeoutError({ timeoutMs })), timeoutMs)
    promise.then(resolve, reject).finally((): void => clearTimeout(timerId))
  })
}

function runChange(change: () => void): void {
  change()
}

/** The text of the `<style>` mermaid wrote into the SVG, or an empty string when there is none. */
function cssOf({ svg }: { readonly svg: string }): string {
  return parseSvg({ svg }).querySelector('style')?.textContent ?? ''
}

function parseSvg({ svg }: { readonly svg: string }): Document {
  return new DOMParser().parseFromString(svg, SVG_MIME_TYPE)
}

/**
 * The outcome for rendered SVG markup. The markup is shown as an image, and an image must be well-formed XML:
 * markup that is not would show as a broken image with the code card hidden, so it is a failed draw instead.
 */
function drawnOutcomeOf({ svg }: { readonly svg: string }): DiagramOutcome {
  const svgDocument: Document = parseSvg({ svg })
  if (svgDocument.querySelector('parsererror') !== null) return { kind: 'failed', message: 'the drawing is not a valid image.' }
  return { kind: 'drawn', imageSource: svgImageSourceOf({ svg }), size: sizeOf({ svgElement: svgDocument.documentElement }) }
}

/**
 * The diagram's own size, from its view box. Mermaid sets `width="100%"`, which gives an image no size of its
 * own, so the browser would stretch every diagram to the full column.
 */
function sizeOf({ svgElement }: { readonly svgElement: Element }): DiagramSize | null {
  const [, , width, height]: number[] = (svgElement.getAttribute('viewBox') ?? '').trim().split(/[\s,]+/).map(Number)
  if (!(width > 0) || !(height > 0)) return null
  return { width: Math.ceil(width), height: Math.ceil(height) }
}

/** Shows the outcome in the slot. The code card stays unless the outcome is `drawn`, which hides it by CSS. */
function settleSlot({ slot, outcome }: { readonly slot: HTMLElement; readonly outcome: DiagramOutcome }): void {
  switch (outcome.kind) {
    case 'drawn':
      slot
        .querySelector(CANVAS_SELECTOR)
        ?.replaceChildren(imageElementOf({ imageSource: outcome.imageSource, size: outcome.size }), expandButtonElement())
      break
    case 'failed':
      slot.append(noteElementOf({ className: 'diagram__error', text: `Diagram could not be drawn: ${outcome.message}` }))
      break
    case 'skipped':
      slot.append(
        noteElementOf({
          className: 'diagram__note',
          text: `Diagram not drawn: the source is over ${MAX_DIAGRAM_SOURCE_CHARS.toLocaleString('en-US')} characters.`
        })
      )
      break
  }
  slot.setAttribute(DIAGRAM_STATE_ATTRIBUTE, outcome.kind)
}

/**
 * The action on a drawn image and on its Expand button. The chat's click handler opens the diagram enlarged
 * (`DiagramViewer`), because a large diagram is scaled down to the chat's width.
 */
export const DIAGRAM_EXPAND_ACTION: string = 'diagram-expand'

/**
 * The width and height attributes give the image its size before it loads, so the transcript does not jump
 * when it does. CSS still shrinks an image wider than the chat and keeps its proportions.
 */
function imageElementOf({ imageSource, size }: { readonly imageSource: string; readonly size: DiagramSize | null }): HTMLImageElement {
  const sizeAttributes: Record<string, string> = size === null ? {} : { width: String(size.width), height: String(size.height) }
  return buildElement({
    tagName: 'img',
    className: 'diagram__image',
    attributes: { alt: 'Diagram', title: 'Click to enlarge', src: imageSource, 'data-action': DIAGRAM_EXPAND_ACTION, ...sizeAttributes }
  })
}

function expandButtonElement(): HTMLButtonElement {
  return buildElement({
    tagName: 'button',
    className: 'btn btn--ghost diagram__expand',
    attributes: { type: 'button', 'data-action': DIAGRAM_EXPAND_ACTION },
    text: 'Expand'
  })
}

function noteElementOf({ className, text }: { readonly className: string; readonly text: string }): HTMLElement {
  return buildElement({ tagName: 'p', className, text })
}

/**
 * A `data:` URI that loads the SVG as an image. The base64 covers the UTF-8 bytes, so labels with
 * characters outside Latin-1 survive.
 */
function svgImageSourceOf({ svg }: { readonly svg: string }): string {
  let binary: string = ''
  for (const byte of new TextEncoder().encode(svg)) binary += String.fromCharCode(byte)
  return `data:image/svg+xml;base64,${btoa(binary)}`
}

/** The first line of an error message. Mermaid's parse messages run to several lines, and the note holds one. */
function firstLineOf({ error }: { readonly error: unknown }): string {
  const message: string = error instanceof Error ? error.message : String(error)
  return message.split('\n')[0].trim()
}

/** The theme is part of the key: the same source drawn in light and dark are two different drawings. */
function cacheKeyOf({ diagramKey, theme }: { readonly diagramKey: string; readonly theme: DiagramTheme }): string {
  return `${theme}:${diagramKey}`
}

/**
 * Settings for every diagram this app draws. Strict security keeps labels as text. Labels stay SVG text, so each
 * drawing is one self-contained image. `suppressErrorRendering` makes a parse error throw without mermaid also
 * drawing its error picture.
 */
function mermaidConfigOf({ theme }: { readonly theme: DiagramTheme }): MermaidConfig {
  return {
    startOnLoad: false,
    securityLevel: 'strict',
    theme,
    htmlLabels: false,
    flowchart: { htmlLabels: false },
    suppressErrorRendering: true
  }
}

/** Imports mermaid on first use, so its code loads only once a diagram reaches the transcript. */
async function loadMermaidModule(): Promise<MermaidApi> {
  return (await import('mermaid')).default
}

/**
 * The app's colour scheme. The app's CSS picks its palette from `data-theme` on the root element (tokens.css),
 * not from the OS setting, so the diagram reads the same attribute.
 */
function appColorScheme(): DiagramColorScheme {
  return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'
}
