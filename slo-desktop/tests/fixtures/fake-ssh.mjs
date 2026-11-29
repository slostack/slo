/**
 * Scripted stand-in for `ssh`, run as `node fake-ssh.mjs <ssh argv...>` through the injectable ssh
 * command of RemoteNodeConnection (113.a.2.9 §11.5). The scenario is chosen by the host, which is the
 * first argument after `--`.
 *
 *   ok.test       runs `fake-helper.mjs answer` on its own stdio and exits with its code
 *   silent.test   runs `fake-helper.mjs silent` on its own stdio, so the probe never gets an answer
 *   drop.test     runs `fake-helper.mjs answer`; 150 ms after the first answer it writes
 *                 `Connection to drop.test closed by remote host.` to stderr, stops the helper and exits 255
 *   auth.test     stderr `Permission denied (publickey).`, exit 255
 *   noisy.test    stderr `Permission denied (publickey).`, then 5000 characters of `x` on the next line, exit 255;
 *                 only the last 4096 stderr characters count, so the line does not classify as auth_failed
 *   hostkey.test  stderr `Host key verification failed.`, exit 255
 *   down.test     stderr `ssh: connect to host down.test port 22: Connection refused`, exit 255
 *   noslo.test    stderr `zsh:1: command not found: slo`, exit 127
 *   old.test      stderr `No such command 'desktop-helper'.`, exit 2
 *   any other     stderr `ssh: Could not resolve hostname <host>`, exit 255
 *
 * The argv must have the shape of §5.1: `-T -e none -o BatchMode=yes ...`, then `--`, then the host,
 * the slo path and `desktop-helper`. Otherwise it writes `fake-ssh: bad argv` to stderr and exits 64.
 *
 * With FAKE_SSH_RECORD set, every start appends its argv as one JSON line. Every helper child that
 * ends appends `{"helperExitCode": <code>}` as one JSON line, so a test can see that the child stopped.
 */
import { spawn } from 'node:child_process'
import { appendFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const FAKE_HELPER_PATH = fileURLToPath(new URL('./fake-helper.mjs', import.meta.url))
const FIXED_OPTION_PREFIX = ['-T', '-e', 'none', '-o', 'BatchMode=yes']
const DROP_DELAY_MS = 150

/** Records the argv, checks its shape, then runs the scenario of the host. */
function main() {
  const argv = process.argv.slice(2)
  recordLine(argv)

  const separatorIndex = argv.indexOf('--')
  const remoteCommand = separatorIndex === -1 ? [] : argv.slice(separatorIndex + 1)

  if (!hasExpectedShape({ argv, separatorIndex, remoteCommand })) {
    process.stderr.write('fake-ssh: bad argv\n')
    process.exitCode = 64
    return
  }
  const [host] = remoteCommand
  runScenario({ host })
}

function hasExpectedShape({ argv, separatorIndex, remoteCommand }) {
  const startsWithFixedOptions = FIXED_OPTION_PREFIX.every((option, index) => argv[index] === option)
  const endsWithHelperCommand = remoteCommand.length === 3 && remoteCommand[2] === 'desktop-helper'
  return startsWithFixedOptions && separatorIndex > 0 && endsWithHelperCommand
}

function runScenario({ host }) {
  const scenario = SCENARIOS[host] ?? unknownHost(host)
  scenario()
}

const SCENARIOS = {
  'ok.test': () => runHelperChild({ helperScenario: 'answer' }),
  'silent.test': () => runHelperChild({ helperScenario: 'silent' }),
  'drop.test': () => runDroppingHelperChild(),
  'auth.test': () => failWith({ stderrLine: 'Permission denied (publickey).', exitCode: 255 }),
  'noisy.test': () =>
    failWithStderr({ stderr: `Permission denied (publickey).\n${'x'.repeat(5_000)}\n`, exitCode: 255 }),
  'hostkey.test': () => failWith({ stderrLine: 'Host key verification failed.', exitCode: 255 }),
  'down.test': () =>
    failWith({ stderrLine: 'ssh: connect to host down.test port 22: Connection refused', exitCode: 255 }),
  'noslo.test': () => failWith({ stderrLine: 'zsh:1: command not found: slo', exitCode: 127 }),
  'old.test': () => failWith({ stderrLine: "No such command 'desktop-helper'.", exitCode: 2 })
}

function unknownHost(host) {
  return () => failWith({ stderrLine: `ssh: Could not resolve hostname ${host}`, exitCode: 255 })
}

/** Runs the helper on this process's own stdio, so the helper reads and writes the ssh pipes directly. */
function runHelperChild({ helperScenario }) {
  const child = spawn(process.execPath, [FAKE_HELPER_PATH, helperScenario], { stdio: 'inherit' })
  child.on('exit', (code) => {
    recordLine({ helperExitCode: code })
    process.exitCode = code ?? 1
  })
}

/** Runs the helper, then drops the connection once its first answer has gone out. */
function runDroppingHelperChild() {
  const child = spawn(process.execPath, [FAKE_HELPER_PATH, 'answer'], { stdio: ['inherit', 'pipe', 'inherit'] })
  let hasDropScheduled = false
  child.stdout.on('data', (chunk) => {
    process.stdout.write(chunk)
    if (hasDropScheduled) return
    hasDropScheduled = true
    setTimeout(() => dropConnection({ child }), DROP_DELAY_MS)
  })
  child.on('exit', (code) => {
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

function recordLine(value) {
  const recordPath = process.env.FAKE_SSH_RECORD
  if (recordPath === undefined || recordPath === '') return
  appendFileSync(recordPath, `${JSON.stringify(value)}\n`)
}

// Last statement on purpose: SCENARIOS and the constants above must be initialised before any scenario runs.
main()
