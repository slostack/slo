# Slo Desktop

A minimal TypeScript + Electron shell. It does not connect to the Slo engine yet.

## Requirements

Node.js 22.12+ (or 20.19+) and npm. A graphical desktop session is required to open the window.

## Run

From `slo-desktop/`:

```bash
npm ci
npm run dev
```

The Electron development renderer is served on `0.0.0.0:9911`. **Electron still needs a graphical desktop session**; if it exits, its development server stops too. To test just the page from a remote machine without launching Electron, run `npm run dev:web` instead and visit `http://<server-ip>:9911/`. This previews the UI only, not native Electron functionality. Prefer an SSH tunnel (`ssh -L 9911:127.0.0.1:9911 user@server`) rather than exposing the dev server to an untrusted network.

If you see `Error: Electron uninstall`, the Electron binary is missing even though its npm package is present. Reinstall it with:

```bash
node node_modules/electron/install.js
npm run dev
```

If the rebuild cannot download Electron, check your network/proxy and Electron download mirror settings, then retry. Running Electron as root on Linux may require a sandbox configuration; use a normal desktop user rather than disabling the sandbox by default.

## Other commands

```bash
npm run typecheck  # Check TypeScript
npm run build      # Build Electron main and renderer
npm start          # Preview the built application
```

## Package for macOS (DMG)

On a Mac, from `slo-desktop/`:

```bash
scripts/build-dmg.sh            # dist/Slo-<version>-arm64.dmg and -x64.dmg, each with a .sha256
scripts/build-dmg.sh --publish  # also uploads them to the GitLab release of the tag at HEAD
```

The script runs `npm ci`, the typecheck and the tests, builds the app and packages it with electron-builder
(`electron-builder.yml`). The version comes from the release tag at HEAD (`v0.36.0` gives `0.36.0`); without a tag
it is a `-dev.<sha>` build, which cannot be published.

- **Why a Mac and not CI:** the DMG format needs `hdiutil`, which only macOS has, and GitLab's hosted macOS
  runners need a paid plan. Build and publish from a Mac after the tag pipeline has created the GitLab release.
- **Where it goes:** each DMG is stored, versioned, in the project's generic package registry
  (`slo-desktop/<version>/`) and linked from the release. The latest release serves it at a fixed URL, which
  get-slo.sh/desktop links to:
  `https://gitlab.com/core-27/slo/-/releases/permalink/latest/downloads/slo-desktop-macos-arm64.dmg` (and `-x64`).
  A release published without DMGs breaks those links, so publish the DMGs for every release.
- **Token:** `GITLAB_TOKEN` with the `api` scope, or the token `glab` is logged in with.
- **Signing:** ad-hoc, not notarized (alpha). macOS blocks the first launch until the user chooses Open Anyway
  in Privacy & Security, or runs `xattr -dr com.apple.quarantine /Applications/Slo.app`.
- **PATH:** an app opened from Finder gets launchd's minimal PATH, so the packaged app reads PATH from the user's
  login shell at startup (`src/main/process/loginShellPath.ts`) to find `slo`. `SLO_DESKTOP_SLO_PATH` still
  overrides the `slo` binary.


The renderer has no Node.js access. There is no preload bridge or Slo backend connection yet; those will be added when needed.
