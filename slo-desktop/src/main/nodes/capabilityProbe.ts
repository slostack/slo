/**
 * Runs the capability probe of a remote node (113.a.2.11 §5): `ssh … -- <host> <slo> --desktop-helper-protocol`.
 * The probe starts nothing on the node. It reports how the child ended and what it printed. Deciding what that
 * answer means is the job of `nodeFailure.ts`.
 */
import { LineProcess, type ProcessCommand, type ProcessExit } from '../process/lineProcess'

/**
 * The characters of stdout the probe keeps. The answer counts only when stdout is exactly `1`, so cutting a
 * longer text does not change the decision, and a huge stdout cannot grow memory.
 */
export const CAPABILITY_STDOUT_MAX_CHARS: number = 64

/** After SIGTERM, a probe that still runs this long later is killed with SIGKILL. */
export const CAPABILITY_PROBE_KILL_AFTER_MS: number = 1_000

const CAPABILITY_PROBE_NAME: string = 'slo-capability-probe'

/** What the probe child did before it ended. */
export interface CapabilityProbeResult {
  /** How the child ended. Its code is null when a signal ended it, or when it never started. */
  readonly exit: ProcessExit
  /** The first characters of stdout, at most `CAPABILITY_STDOUT_MAX_CHARS`. Not trimmed. */
  readonly stdout: string
  /** True when the child ran past the timeout and the probe killed it. */
  readonly timedOut: boolean
}

/** Inputs for {@link CapabilityProbe}. */
export interface CapabilityProbeOptions {
  /** The ssh executable and its arguments for the probe. Spawned without a shell. */
  readonly command: ProcessCommand
  /** Milliseconds after `start` before the child is killed. */
  readonly timeoutMs: number
  /** Receives each stderr chunk of the child as text. */
  readonly onStderr?: (chunk: string) => void
  /** Called once when the child has exited or never started. A probe stopped by `stop` reports as well. */
  readonly onExit: (result: CapabilityProbeResult) => void
}

/**
 * One run of the capability probe child. Single use, like {@link LineProcess}: call `start` once and wait for `onExit`.
 */
export class CapabilityProbe {
  private readonly lineProcess: LineProcess
  private readonly onExit: (result: CapabilityProbeResult) => void
  private readonly timeoutMs: number
  private stdout: string = ''
  private hasTimedOut: boolean = false
  private timeoutTimer: ReturnType<typeof setTimeout> | null = null

  constructor(options: CapabilityProbeOptions) {
    this.onExit = options.onExit
    this.timeoutMs = options.timeoutMs
    this.lineProcess = new LineProcess({
      name: CAPABILITY_PROBE_NAME,
      command: options.command,
      onStdout: (chunk: string): void => {
        this.receiveStdout({ chunk })
      },
      // The answer is a single line of text, not a frame, so no line is parsed.
      onMessage: (): void => undefined,
      onExit: (exit: ProcessExit): void => {
        this.handleExit({ exit })
      },
      onStderr: options.onStderr
    })
  }

  /** Spawns the child and arms the timeout. */
  start(): void {
    this.lineProcess.start()
    this.timeoutTimer = setTimeout((): void => {
      this.expire()
    }, this.timeoutMs)
  }

  /**
   * Closes the child's stdin, sends SIGTERM at once and SIGKILL one second later if the child still runs.
   * Resolves once the child has exited. Resolves at once when the child has already ended.
   */
  async stop(): Promise<void> {
    this.clearTimeout()
    await this.lineProcess.stop({ graceMs: 0, killAfterMs: CAPABILITY_PROBE_KILL_AFTER_MS })
  }

  private expire(): void {
    this.timeoutTimer = null
    this.hasTimedOut = true
    void this.stop()
  }

  private receiveStdout({ chunk }: { readonly chunk: string }): void {
    this.stdout = `${this.stdout}${chunk}`.slice(0, CAPABILITY_STDOUT_MAX_CHARS)
  }

  private handleExit({ exit }: { readonly exit: ProcessExit }): void {
    this.clearTimeout()
    this.onExit({ exit, stdout: this.stdout, timedOut: this.hasTimedOut })
  }

  private clearTimeout(): void {
    if (this.timeoutTimer !== null) clearTimeout(this.timeoutTimer)
    this.timeoutTimer = null
  }
}
