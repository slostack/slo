import { spawn, type ChildProcessByStdio } from 'node:child_process'
import type { Readable, Writable } from 'node:stream'

/**
 * How long a child's stdout may stay open after the child exits before its exit is reported anyway.
 * A stray grandchild that inherited the pipe would otherwise hold the exit back, and a stop with it.
 */
export const EXIT_DRAIN_TIMEOUT_MS: number = 1_000

/**
 * The longest stdout line that is kept, in UTF-16 units. The Slo protocols write at most 2 MiB of UTF-8 per
 * line (`MAX_FRAME_BYTES` in `slo/src/desktop/protocol.py`), which is never more units than this, so a valid
 * frame always fits. A longer line is dropped: a remote helper is untrusted and must not grow main's memory
 * without bound (113.a.2.9 §9 item 9).
 */
export const MAX_STDOUT_LINE_CHARS: number = 2 * 1024 * 1024

/** How one child ended. */
export interface ProcessExit {
  /** The exit code. Null when a signal ended the child or when the executable could not start. */
  readonly code: number | null
  /** The errno code of the failed spawn, such as `ENOENT`. Null when the executable started. */
  readonly spawnErrorCode: string | null
}

/** An executable and its arguments. Always spawned without a shell. */
export interface ProcessCommand {
  readonly executable: string
  readonly args: readonly string[]
}

/**
 * Options for one child process. Use the name as a log label; the process itself carries no
 * message meaning, so every owner that composes a LineProcess defines its own frames.
 */
export interface LineProcessOptions {
  /** Label written before forwarded stderr and diagnostics, for example `slo-helper`. */
  readonly name: string
  readonly command: ProcessCommand
  /** Working directory of the child. Inherits the parent's directory when omitted. */
  readonly cwd?: string
  /** Receives each stdout line that parses as JSON, in arrival order. */
  readonly onMessage: (message: unknown) => void
  /** Called once when the child has exited and its stdout is drained, or when the executable could not start. */
  readonly onExit: (exit: ProcessExit) => void
  /** Receives each stderr chunk as text, after it is forwarded to the log. */
  readonly onStderr?: (chunk: string) => void
  /**
   * Receives each stdout chunk as raw text, before it is split into lines and parsed. Use it when the
   * output is not JSON, or when every byte matters, such as the one-line answer of a capability probe.
   */
  readonly onStdout?: (chunk: string) => void
}

type ChildWithPipes = ChildProcessByStdio<Writable, Readable, Readable>

/**
 * Runs one child process that exchanges one JSON object per line over stdin and stdout.
 *
 * The instance is single use: `start()` spawns the child once. Create a new instance to run
 * another child. Stdout is split on `\n`, so a chunk may end in the middle of a line or of a
 * UTF-8 character. Stdout lines that are not JSON, or longer than `MAX_STDOUT_LINE_CHARS`, are logged
 * and skipped. Stderr is forwarded to `console.error`.
 */
export class LineProcess {
  private readonly options: LineProcessOptions
  private child: ChildWithPipes | null = null
  private hasExited = false
  private pendingStdout = ''
  /** True while the rest of a line that passed the limit is still arriving. That rest is dropped up to its newline. */
  private isDroppingOversizedLine = false
  private exitDrainTimer: ReturnType<typeof setTimeout> | null = null
  private readonly exited: Promise<void>
  private resolveExited: () => void = () => undefined

  constructor(options: LineProcessOptions) {
    this.options = options
    this.exited = new Promise<void>((resolve) => {
      this.resolveExited = resolve
    })
  }

  /** Spawns the child. Throws when called a second time, because the instance is single use. */
  start(): void {
    if (this.child !== null) throw new Error(`${this.options.name} process was already started`)
    // The child inherits this process's environment, so SLO_HOME and PATH reach the helper.
    const child = spawn(this.options.command.executable, [...this.options.command.args], {
      cwd: this.options.cwd,
      env: process.env,
      shell: false,
      stdio: ['pipe', 'pipe', 'pipe']
    })
    this.child = child
    child.stdin.on('error', (error: NodeJS.ErrnoException) => {
      this.logDiagnostic(`stdin error ${error.code ?? 'unknown'}`)
    })
    child.stdout.setEncoding('utf8')
    child.stdout.on('data', (chunk: string) => {
      this.receiveStdout(chunk)
    })
    child.stderr.setEncoding('utf8')
    child.stderr.on('data', (chunk: string) => {
      this.forwardStderr(chunk)
    })
    child.on('error', (error: NodeJS.ErrnoException) => {
      this.handleChildError({ child, error })
    })
    // `exit` can come before stdout has drained, so it starts a short wait. `close` means the pipes have closed.
    child.on('exit', (code: number | null) => {
      this.startExitDrain({ code })
    })
    child.on('close', (code: number | null) => {
      this.clearExitDrain()
      this.reportDrainedExit({ code })
    })
  }

  /** Reports whether the child was started and has not exited yet. */
  isRunning(): boolean {
    return this.runningChild() !== null
  }

  /**
   * Writes one JSON line to stdin. Returns false when the child cannot accept input, because it
   * has exited or stdin was closed. A `true` result does not promise the child will answer.
   */
  writeMessage(message: unknown): boolean {
    const child = this.runningChild()
    if (child === null || child.stdin.writableEnded) return false
    child.stdin.write(`${JSON.stringify(message)}\n`)
    return true
  }

  /**
   * Closes stdin, waits up to `graceMs` for the child to exit, then sends SIGTERM. When `killAfterMs`
   * is given, sends SIGKILL that many milliseconds after SIGTERM if the child still runs.
   *
   * Resolves once the exit has been reported. Resolves at once when the child is not running.
   *
   * @param {{ graceMs: number; killAfterMs?: number }} input - Milliseconds before SIGTERM, and
   * optionally milliseconds after SIGTERM before SIGKILL. Omit `killAfterMs` to leave the child alone
   * after SIGTERM.
   */
  async stop(input: { readonly graceMs: number; readonly killAfterMs?: number }): Promise<void> {
    const child = this.runningChild()
    if (child === null) return
    if (!child.stdin.writableEnded) child.stdin.end()
    const terminationTimers: ReturnType<typeof setTimeout>[] = [
      setTimeout(() => {
        this.sendSignal('SIGTERM')
      }, input.graceMs)
    ]
    if (input.killAfterMs !== undefined) {
      terminationTimers.push(
        setTimeout(() => {
          this.sendSignal('SIGKILL')
        }, input.graceMs + input.killAfterMs)
      )
    }
    try {
      await this.exited
    } finally {
      terminationTimers.forEach((timer: ReturnType<typeof setTimeout>) => {
        clearTimeout(timer)
      })
    }
  }

  private runningChild(): ChildWithPipes | null {
    return this.hasExited ? null : this.child
  }

  private sendSignal(signal: NodeJS.Signals): void {
    this.runningChild()?.kill(signal)
  }

  private handleChildError(input: { readonly child: ChildWithPipes; readonly error: NodeJS.ErrnoException }): void {
    this.logDiagnostic(`process error ${input.error.code ?? 'unknown'}`)
    // A failed spawn has no pid and emits no `exit`. Report it now; the `close` that follows
    // carries a meaningless code, so reportExit ignores it.
    if (input.child.pid === undefined) this.reportExit({ code: null, spawnErrorCode: input.error.code ?? 'unknown' })
  }

  private receiveStdout(chunk: string): void {
    // Output after the exit was reported comes from a grandchild that kept the pipe open. It is not the child's.
    if (this.hasExited) return
    this.options.onStdout?.(chunk)
    const lines = `${this.pendingStdout}${chunk}`.split('\n')
    this.pendingStdout = lines.pop() ?? ''
    for (const line of lines) this.receiveTerminatedLine(line)
    this.dropPendingLineOverLimit()
  }

  /** A final line without a trailing newline still counts, if it is complete JSON. */
  private receiveEndOfStdout(): void {
    const unterminatedLine = this.pendingStdout
    this.pendingStdout = ''
    this.receiveTerminatedLine(unterminatedLine)
  }

  /** Delivers one line that has ended, unless it is the end of a line that passed the limit, or passes it itself. */
  private receiveTerminatedLine(line: string): void {
    if (this.isDroppingOversizedLine) {
      this.isDroppingOversizedLine = false
      return
    }
    if (line.length > MAX_STDOUT_LINE_CHARS) {
      this.logOversizedLine()
      return
    }
    this.receiveLine(line)
  }

  /** Frees a line that passed the limit before its newline arrived, so the buffer never holds more than the limit. */
  private dropPendingLineOverLimit(): void {
    if (this.pendingStdout.length <= MAX_STDOUT_LINE_CHARS) return
    if (!this.isDroppingOversizedLine) this.logOversizedLine()
    this.isDroppingOversizedLine = true
    this.pendingStdout = ''
  }

  private logOversizedLine(): void {
    this.logDiagnostic(`dropped a stdout line longer than ${MAX_STDOUT_LINE_CHARS} characters`)
  }

  private receiveLine(line: string): void {
    if (line.trim() === '') return
    const parsed = parseJsonLine(line)
    if (parsed === null) {
      this.logDiagnostic(`ignored a stdout line that is not JSON (${line.length} characters)`)
      return
    }
    this.options.onMessage(parsed.value)
  }

  private forwardStderr(chunk: string): void {
    const text = chunk.trimEnd()
    if (text !== '') this.logDiagnostic(text)
    this.options.onStderr?.(chunk)
  }

  private startExitDrain({ code }: { readonly code: number | null }): void {
    this.exitDrainTimer = setTimeout((): void => {
      this.exitDrainTimer = null
      this.reportDrainedExit({ code })
    }, EXIT_DRAIN_TIMEOUT_MS)
  }

  private clearExitDrain(): void {
    if (this.exitDrainTimer !== null) clearTimeout(this.exitDrainTimer)
    this.exitDrainTimer = null
  }

  /** Delivers the last complete stdout line, then reports the exit. Used at `close`, or when the drain times out. */
  private reportDrainedExit({ code }: { readonly code: number | null }): void {
    this.receiveEndOfStdout()
    this.reportExit({ code, spawnErrorCode: null })
  }

  private reportExit(exit: ProcessExit): void {
    if (this.hasExited) return
    this.hasExited = true
    try {
      this.options.onExit(exit)
    } finally {
      this.resolveExited()
    }
  }

  private logDiagnostic(text: string): void {
    console.error(`[${this.options.name}] ${text}`)
  }
}

function parseJsonLine(line: string): { readonly value: unknown } | null {
  try {
    return { value: JSON.parse(line) }
  } catch {
    return null
  }
}
