/// <reference types="vite/client" />
import EditorWorker from 'monaco-editor/editor/editor.worker?worker'
import CssWorker from 'monaco-editor/language/css/css.worker?worker'
import HtmlWorker from 'monaco-editor/language/html/html.worker?worker'
import JsonWorker from 'monaco-editor/language/json/json.worker?worker'
import TypeScriptWorker from 'monaco-editor/language/typescript/ts.worker?worker'

/**
 * Monaco's web workers, one per language service plus the editor's own. Vite's `?worker` (never `?worker&inline`,
 * which would be a `blob:` URL) with `worker.format: 'es'` (electron.vite.config.ts) emits each as an asset file of
 * our origin, so they load under `worker-src 'self'` from `file://` (RESEARCH.md, spike S1b).
 */
const WORKER_BY_LABEL: Readonly<Record<string, new () => Worker>> = {
  json: JsonWorker,
  css: CssWorker,
  scss: CssWorker,
  less: CssWorker,
  html: HtmlWorker,
  handlebars: HtmlWorker,
  razor: HtmlWorker,
  typescript: TypeScriptWorker,
  javascript: TypeScriptWorker
}

/** Tells Monaco how to start a worker. Runs before the first editor is created; running it again changes nothing. */
export function installMonacoWorkers(): void {
  self.MonacoEnvironment = {
    getWorker: (_workerId: string, label: string): Worker => new (Object.hasOwn(WORKER_BY_LABEL, label) ? WORKER_BY_LABEL[label] : EditorWorker)()
  }
}
