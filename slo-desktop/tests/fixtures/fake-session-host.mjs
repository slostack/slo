/**
 * Scripted stand-in for `slo session-host`, speaking the frame shape of 113.a.2.4 §7.1.
 * Run as `node fake-session-host.mjs <scenario> <logPath> session-host --workdir <path> [--resume <id>]`.
 *
 * Every run appends its events to <logPath>, one per line, so a test can see which trigger reached
 * the host.
 *
 *   ready                    sends ready; stops on a shutdown frame or on the end of stdin
 *   ready-ignores-stdin-eof  sends ready; stops on a shutdown frame, ignores the end of stdin
 *   honors-sigterm           sends ready; ignores shutdown and stdin end, stops on SIGTERM
 *   ignores-sigterm          sends ready; ignores shutdown, stdin end and SIGTERM (only SIGKILL ends it)
 *   ready-then-crash         sends ready, then exits with code 1 without a stopped frame
 *   owned-elsewhere          sends owned_elsewhere and exits with code 3
 *   failed                   sends failed{session_build_failed} and exits with code 1
 *   report-invocation        sends failed whose message is the argv and cwd it was started with
 *   exit-before-ready        exits with code 1 without sending a frame
 *   silent                   sends nothing; stops on SIGTERM
 */
import { appendFileSync } from 'node:fs'
import readline from 'node:readline'

const [scenario, logPath, ...hostArgs] = process.argv.slice(2)
const NEW_SESSION_ID = '2b7e1f0a-9c3d-4e5f-8a6b-7c8d9e0f1a2b'
const OWNER_ID = 'owner-fixture'
const CRASH_DELAY_MS = 50
const resumeIndex = hostArgs.indexOf('--resume')
const sessionId = resumeIndex === -1 ? NEW_SESSION_ID : hostArgs[resumeIndex + 1]

record('spawn')
runScenario()

function runScenario() {
  switch (scenario) {
    case 'exit-before-ready':
      process.exit(1)
    case 'owned-elsewhere':
      writeFrame({ frame: 'owned_elsewhere', session_id: sessionId })
      process.exit(3)
    case 'failed':
      writeFrame(failedFrame('Session could not be built.'))
      process.exit(1)
    case 'report-invocation':
      writeFrame(failedFrame(JSON.stringify({ argv: hostArgs, cwd: process.cwd() })))
      process.exit(1)
    case 'silent':
      onSigterm(() => process.exit(0))
      keepAlive()
      return
    default:
      startReadyHost()
  }
}

function startReadyHost() {
  writeFrame({ frame: 'ready', session_id: sessionId, owner_id: OWNER_ID })
  if (scenario === 'ready-then-crash') {
    setTimeout(() => process.exit(1), CRASH_DELAY_MS)
    return
  }
  if (scenario === 'honors-sigterm') onSigterm(() => stopWith('signal'))
  if (scenario === 'ignores-sigterm') onSigterm(() => {})

  const stdinLines = readline.createInterface({ input: process.stdin })
  stdinLines.on('line', (line) => {
    if (JSON.parse(line).frame !== 'shutdown') return
    record('shutdown-frame')
    if (scenario === 'ready' || scenario === 'ready-ignores-stdin-eof') stopWith('shutdown_requested')
  })
  stdinLines.on('close', () => {
    record('stdin-end')
    if (scenario === 'ready') stopWith('stdin_closed')
    else keepAlive()
  })
}

function onSigterm(handler) {
  process.on('SIGTERM', () => {
    record('sigterm')
    handler()
  })
}

function stopWith(reason) {
  writeFrame({ frame: 'stopped', reason })
  process.exit(0)
}

function keepAlive() {
  setInterval(() => {}, 60_000)
}

function failedFrame(message) {
  return { frame: 'failed', code: 'session_build_failed', message }
}

function record(event) {
  appendFileSync(logPath, `${event}\n`)
}

function writeFrame(frame) {
  process.stdout.write(`${JSON.stringify({ protocol_version: 1, ...frame })}\n`)
}
