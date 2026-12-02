/**
 * Scripted stand-in for `ssh`, run as `node fake-ssh.mjs <ssh argv...>` through the injectable ssh
 * command of RemoteNodeConnection (113.a.2.9 §11.5, 113.a.2.11 §5). The scenario is chosen by the host,
 * which is the first argument after `--`. The remote command is either the capability probe,
 * `<slo> --desktop-helper-protocol`, or the helper, `<slo> desktop-helper`.
 *
 * Capability probe:
 *   ok.test, silent.test, drop.test, busy.test, slow-exit.test, nolock.test, late-release.test
 *                       prints `1` and exits 0
 *   probe-hang.test     prints nothing and never exits, so the desktop must kill it
 *   probe-refused.test  stderr `Error: No such option: --desktop-helper-protocol`, exit 2
 *   any other host      the failure named below
 *
 * Helper:
 *   ok.test         runs `fake-helper.mjs answer` on its own stdio and exits with its code
 *   silent.test     runs `fake-helper.mjs silent`, so the request never gets an answer
 *   drop.test       runs `fake-helper.mjs answer`; 150 ms after the first answer it writes
 *                   `Connection to drop.test closed by remote host.` to stderr, stops the helper and exits 255
 *   busy.test       runs `fake-helper.mjs exit-75`: another desktop helper already runs on the node
 *   slow-exit.test  runs `fake-helper.mjs ignore-stdin-close`: never answers and keeps running after its
 *                   stdin closes, so the desktop must wait for SIGTERM
 *   nolock.test     runs `fake-helper.mjs exit-73`: the helper cannot create its instance lock
 *   late-release.test  a helper whose lock outlives its ssh child, as a real helper holds its lock until its
 *                   process exits. Runs `answer`. When this fake ssh ends, it writes the time to the file named by
 *                   FAKE_SSH_LOCK_FILE. A helper started less than FAKE_SSH_LOCK_LINGER_MS after that time runs
 *                   `exit-75` instead, and leaves the file as it is.
 *
 * Failures (both roles):
 *   auth.test     stderr `Permission denied (publickey).`, exit 255
 *   noisy.test    stderr `Permission denied (publickey).`, then 5000 characters of `x` on the next line, exit 255;
 *                 only the last 4096 stderr characters count, so the line does not classify as auth_failed
 *   hostkey.test  stderr `Host key verification failed.`, exit 255
 *   down.test     stderr `ssh: connect to host down.test port 22: Connection refused`, exit 255
 *   noslo.test    stderr `zsh:1: command not found: slo`, exit 127
 *   old.test      stderr `No such command 'desktop-helper'.`, exit 2
 *   any other     stderr `ssh: Could not resolve hostname <host>`, exit 255
 *
 * The argv must have the shape of §5.1: `-T -e none -o BatchMode=yes ...`, then `--`, then the host, the
 * slo path and either `--desktop-helper-protocol` or `desktop-helper`. Otherwise it writes
 * `fake-ssh: bad argv` to stderr and exits 64.
 *
 * With FAKE_SSH_RECORD set, each start appends `{"event":"start","pid":N,"role":"probe"|"helper","argv":[...]}`
 * and each process end appends `{"event":"end","pid":N}`. A helper child that ends appends
 * `{"helperExitCode": <code>}`. SIGTERM stops the helper child too, so a killed fake ssh leaves nothing running.
 */
import { spawn } from 'node:child_process'
import { appendFileSync, existsSync, readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const FAKE_HELPER_PATH = fileURLToPath(new URL('./fake-helper.mjs', import.meta.url))
const FIXED_OPTION_PREFIX = ['-T', '-e', 'none', '-o', 'BatchMode=yes']
const DROP_DELAY_MS = 150
const PROBE_FLAG = '--desktop-helper-protocol'
const HELPER_SUBCOMMAND = 'desktop-helper'
const PROBE_HANG_HOST = 'probe-hang.test'
const LATE_RELEASE_HOST = 'late-release.test'

/** Hosts whose Slo answers the capability probe with `1`, and the helper scenario each one runs. */
const HELPER_SCENARIOS = {
  'ok.test': 'answer',
  'silent.test': 'silent',
  'drop.test': 'answer',
  'busy.test': 'exit-75',
  'slow-exit.test': 'ignore-stdin-close',
  'nolock.test': 'exit-73',
  'late-release.test': 'answer'
}

const FAILURE_SCENARIOS = {
  'auth.test': () => failWith({ stderrLine: 'Permission denied (publickey).', exitCode: 255 }),
  'noisy.test': () =>
    failWithStderr({ stderr: `Permission denied (publickey).\n${'x'.repeat(5_000)}\n`, exitCode: 255 }),
  'hostkey.test': () => failWith({ stderrLine: 'Host key verification failed.', exitCode: 255 }),
  'down.test': () =>
    failWith({ stderrLine: 'ssh: connect to host down.test port 22: Connection refused', exitCode: 255 }),
  'noslo.test': () => failWith({ stderrLine: 'zsh:1: command not found: slo', exitCode: 127 }),
  'old.test': () => failWith({ stderrLine: "No such command 'desktop-helper'.", exitCode: 2 }),
  'probe-refused.test': () =>
    failWithStderr({
      stderr:
        "Usage: slo [OPTIONS] COMMAND [ARGS]...\nTry 'slo --help' for help.\n\nError: No such option: --desktop-helper-protocol\n",
      exitCode: 2
    })
}

/** The child of the helper role, so SIGTERM can stop it along with this process. */
let helperChild = null

/** Records the argv, checks its shape, then runs the scenario of the host and the role. */
function main() {
  const argv = process.argv.slice(2)
  const separatorIndex = argv.indexOf('--')
  const remoteCommand = separatorIndex === -1 ? [] : argv.slice(separatorIndex + 1)
  const role = roleOf({ remoteCommand })

  if (!hasExpectedShape({ argv, separatorIndex, role })) {
    process.stderr.write('fake-ssh: bad argv\n')
    process.exitCode = 64
    return
  }
  recordLine({ event: 'start', pid: process.pid, role, argv })
  process.on('exit', () => recordLine({ event: 'end', pid: process.pid }))
  process.on('SIGTERM', () => {
    helperChild?.kill('SIGTERM')
    process.exit(143)
  })

  const [host] = remoteCommand
  if (role === 'probe') {
    runProbe({ host })
    return
  }
  runHelper({ host })
}

/** `probe` for the capability probe, `helper` for `desktop-helper`, null for any other remote command. */
function roleOf({ remoteCommand }) {
  if (remoteCommand.length !== 3) return null
  if (remoteCommand[2] === PROBE_FLAG) return 'probe'
  if (remoteCommand[2] === HELPER_SUBCOMMAND) return 'helper'
  return null
}

function hasExpectedShape({ argv, separatorIndex, role }) {
  const startsWithFixedOptions = FIXED_OPTION_PREFIX.every((option, index) => argv[index] === option)
  return startsWithFixedOptions && separatorIndex > 0 && role !== null
}

function runProbe({ host }) {
  if (host === PROBE_HANG_HOST) {
    keepRunningUntilKilled()
    return
  }
  if (Object.hasOwn(HELPER_SCENARIOS, host)) {
    writeAndExit({ stdout: '1\n', exitCode: 0 })
    return
  }
  runFailure({ host })
}

function runHelper({ host }) {
  if (host === 'drop.test') {
    runDroppingHelperChild()
    return
  }
  if (host === LATE_RELEASE_HOST) {
    runLateReleaseHelperChild()
    return
  }
  if (Object.hasOwn(HELPER_SCENARIOS, host)) {
    runHelperChild({ helperScenario: HELPER_SCENARIOS[host] })
    return
  }
  runFailure({ host })
}

/**
 * While the lock of the previous helper is still held, this helper exits 75. Otherwise it answers, and its lock
 * is held from the end of this process for FAKE_SSH_LOCK_LINGER_MS.
 */
function runLateReleaseHelperChild() {
  const lockPath = process.env.FAKE_SSH_LOCK_FILE ?? ''
  const lingerMs = Number(process.env.FAKE_SSH_LOCK_LINGER_MS ?? '0')
  const releasedAtMs = existsSync(lockPath) ? Number(readFileSync(lockPath, 'utf8')) + lingerMs : 0
  if (Date.now() < releasedAtMs) {
    runHelperChild({ helperScenario: 'exit-75' })
    return
  }
  process.on('exit', () => writeFileSync(lockPath, String(Date.now())))
  runHelperChild({ helperScenario: 'answer' })
}

function runFailure({ host }) {
  const scenario = Object.hasOwn(FAILURE_SCENARIOS, host) ? FAILURE_SCENARIOS[host] : unknownHost(host)
  scenario()
}

function unknownHost(host) {
  return () => failWith({ stderrLine: `ssh: Could not resolve hostname ${host}`, exitCode: 255 })
}

/** Never answers and never exits. The desktop has to stop it with SIGTERM. */
function keepRunningUntilKilled() {
  setInterval(() => {}, 60_000)
}

/** Runs the helper on this process's own stdio, so the helper reads and writes the ssh pipes directly. */
function runHelperChild({ helperScenario }) {
  helperChild = spawn(process.execPath, [FAKE_HELPER_PATH, helperScenario], { stdio: 'inherit' })
  helperChild.on('exit', (code) => {
    recordLine({ helperExitCode: code })
    process.exitCode = code ?? 1
  })
}

/** Runs the helper, then drops the connection once its first answer has gone out. */
function runDroppingHelperChild() {
  helperChild = spawn(process.execPath, [FAKE_HELPER_PATH, 'answer'], { stdio: ['inherit', 'pipe', 'inherit'] })
  let hasDropScheduled = false
  helperChild.stdout.on('data', (chunk) => {
    process.stdout.write(chunk)
    if (hasDropScheduled) return
    hasDropScheduled = true
    setTimeout(() => dropConnection({ child: helperChild }), DROP_DELAY_MS)
  })
  helperChild.on('exit', (code) => {
    recordLine({ helperExitCode: code })
  })
}

function dropConnection({ child }) {
  process.stderr.write('Connection to drop.test closed by remote host.\n')
  process.exitCode = 255
  child.kill()
}

/** Writes one stderr line and exits. */
function failWith({ stderrLine, exitCode }) {
  failWithStderr({ stderr: `${stderrLine}\n`, exitCode })
}

/** Writes the given stderr text and exits. The exit waits for the write so no text is lost. */
function failWithStderr({ stderr, exitCode }) {
  process.stderr.write(stderr, () => {
    process.exit(exitCode)
  })
}

/** Writes the given stdout text and exits. The exit waits for the write so no text is lost. */
function writeAndExit({ stdout, exitCode }) {
  process.stdout.write(stdout, () => {
    process.exit(exitCode)
  })
}

function recordLine(value) {
  const recordPath = process.env.FAKE_SSH_RECORD
  if (recordPath === undefined || recordPath === '') return
  appendFileSync(recordPath, `${JSON.stringify(value)}\n`)
}

// Last statement on purpose: the scenario maps and the constants above must be initialised before any scenario runs.
main()
