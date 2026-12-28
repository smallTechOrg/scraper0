# The runner app

`desktop/` is an installable app around the local runner (`scraper0 agent`, spec/local-runner.md) for people who don't use a terminal: an icon by the clock on Windows or in the menu bar on a Mac, and a small window.

## How it is put together

- **The runner** is `src/scraper0/agent/`, packaged with PyInstaller (`desktop/engine/engine.spec`). `scraper0 agent app` (`agent/app.py`) is its interface: JSON lines, commands on stdin, state on stdout.
- **The shell** is Tauri (`desktop/src-tauri/src/main.rs`): tray icon, window, start at login, updates. It starts the runner, restarts it when it ends by itself, and does no scraping.
- **The window** is plain HTML and JavaScript in `desktop/ui/`.
- **On a person's computer:** the pairing, the Chrome profile and the list of recent jobs are in `~/.scraper0/app`. This is separate from the command-line runner's `~/.scraper0/agent`. The runner's log is `runner.log` in the system's log folder for `in.smalltech.scraper0.runner`.
- **Chrome** is the person's installed Google Chrome. None is packaged.

## What needs a new version

A site's plan (steps, addresses, selectors, limits, pacing) comes from the server with each job, so changing it in scraper0 reaches every installed app on its next job. A new version is needed for changes in `src/scraper0/agent/` or `src/scraper0/core/`: a new kind of step, how posts are collected, a bug in the runner. A plan that needs a newer runner than the one asking is refused with `runner_outdated`.

## Release a version

1. Set the same version in `src/scraper0/__init__.py`, `desktop/src-tauri/tauri.conf.json` and `desktop/src-tauri/Cargo.toml` (`desktop/check_version.py` checks them).
2. Merge, then tag that commit: `git tag app-v0.2.4 && git push origin app-v0.2.4`.
3. `.github/workflows/app.yml` builds the installers, drives the packaged runner in real Chrome on each system, and publishes a GitHub release. Installed apps look for one about every six hours, and install it between two jobs. A look or a download that fails is tried again after ten minutes, then after twice as long each time; the runner's log says why (`app_update_failed`).

The dashboard's download buttons point at the latest release, so don't publish other kinds of releases in this repository as "latest".

## Keys

- **Update signing.** Installed apps accept only updates signed with the private key behind `plugins.updater.pubkey` in `tauri.conf.json`. The key and its password are the repository secrets `APP_UPDATE_SIGNING_KEY` and `APP_UPDATE_SIGNING_PASSWORD` (Tauri's signer can't open a key made with an empty password). If either is lost, installed apps can't be updated any more and everyone has to install the app again, so keep a copy of both in the password manager.
- **System signing.** The installers aren't signed yet, so Windows and macOS warn on the first install. That needs a Windows code-signing certificate and an Apple Developer account.
