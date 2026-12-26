# Development, Packaging & Testing

This document covers building TailRemote from source, signing/notarizing macOS releases, and running end-to-end tests.

---

## Build from Source

### macOS
Requires Xcode Command Line Tools (Swift 5.10+) on Apple Silicon (macOS 13.0+) and CMake for the first Mbed TLS build. To build and sign the fork without replacing the running host:

```sh
./macos/build.sh --release
macos/.build/TailRemote.app/Contents/MacOS/TailRemote --version
```

Local builds use the first `## vX.Y.Z` release in `CHANGELOG.md`. `--version` shows the source revision, for example `2.5.0+custom.c542916846`, with `.dirty` for uncommitted changes. Source archives without Git metadata report `2.5.0+custom`. Finder, host status and the updater use the numeric version. A newer official update will replace the fork, so rebuild from source to keep the custom shortcuts.

Quit TailRemote before installing. For a per-user install:

```sh
./macos/install.sh
open ~/Applications/TailRemote.app
```

To replace a system-wide installation instead, run `./macos/install.sh --system` and `open /Applications/TailRemote.app`. Both install modes build from source and link `tailremote` in `/opt/homebrew/bin` if writable, otherwise `~/.local/bin`.

With GitHub Actions enabled, **CI Checks** builds a versioned macOS ZIP on pushes to `main` that change the Mac host, viewer, shared dependencies or changelog. You can also run the workflow manually. The artifact is ad hoc signed, not notarized. Build locally to reuse your installed signing identity and avoid resetting macOS permissions.

Local builds use a separate **Remote Unlock** helper. After switching from the official release or an older fork build, enable **Remote Unlock** in TailRemote and approve it in **System Settings → General → Login Items & Extensions** if prompted. Run `tailremote status` and look for `Remote Unlock: Ready`. This checks that the helper accepts the host connection without sending keyboard or mouse input. The host can be ready even if Remote Unlock is disabled or not responding.

Settings are persisted in `~/Library/Application Support/TailRemote/settings.json`.

### Windows
Requires CMake 3.24+ and Visual Studio 2022 Build Tools. See [windows/README.md](../windows/README.md) for full Windows setup and build instructions:

```powershell
.\windows\build.ps1 -Architecture x64
```

### Omarchy / Arch Linux
Requires CMake, Ninja, GCC, `wayland`, `wayland-protocols`, `libpipewire`, `wl-clipboard`, and `curl`:

```sh
./tailrtc/scripts/build_mbedtls_min.sh
cmake -S linux -B linux/build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build linux/build
ctest --test-dir linux/build --output-on-failure
```

### Slim WebRTC Source Build (macOS Benchmark / Receiver Harness Only)
Production macOS, Windows, and Linux builds use the in-tree C `tailrtc/` engine. If you want to run the macOS head-to-head `MediaTransport` benchmark against libwebrtc M158 as a reference receiver:

```sh
# macOS: build slim WebRTC.xcframework for the reference receiver / benchmark harness
./scripts/webrtc/build-macos.sh
TAILREMOTE_WEBRTC_LOCAL_PATH=/path/to/WebRTC.xcframework swift test --package-path macos
```

---

## Packaging & Notarization (macOS Release)

To build a signed `.dmg` and `.zip` for distribution (requires a `Developer ID Application` certificate):

```sh
# One-time setup for Apple notarization credentials
xcrun notarytool store-credentials tailremote \
  --apple-id <your-apple-id> \
  --team-id <YOUR_TEAM_ID> \
  --password <app-specific-password>

# Build, sign with hardened runtime, notarize, and staple
NOTARY_PROFILE=tailremote ./macos/release.sh
```

Output artifacts are written to `macos/dist/`.

---

## End-to-End Tests

With a virtual display active on macOS, run the visual input fixture on the host:

```sh
swift tests/e2e/input-fixture.swift
```

On the viewer machine (Chrome + Node.js 22+):

```sh
HEADED=1 node tests/e2e/viewer.mjs "$HOST_URL/display/virtual" --fixture
```
