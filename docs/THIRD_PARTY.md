# Third-party source reuse

Status: files adapted from Opensky are in use for desktop testing. Airglide was not copied.
Update this file in the same commit that adds or changes third-party source.

| Project | License (LICENSE file read 2026-12-27) | Audited commit | Use |
| --- | --- | --- | --- |
| saadkamal/opensky | MIT, (c) 2026 Saad Kamal and Opensky contributors | 750e35a77b5ab84864f2268a798d408f5f34c7a8 | Desktop worker, see below |
| castor639/airglide | MIT, (c) 2026 Airglide contributors | bcf369ae420cce96260c71ec3f9ee6dd64bc7592 | Possible later reference. Nothing copied, and not consulted for the current code |
| axe-core 4.10.3 | MPL-2.0 | npm tarball, integrity checked | Vendored unmodified in `workers/omniqa_worker/vendor/axe`; runs in audited pages |

## Used by the checks

| Item | License | Source | Use |
| --- | --- | --- | --- |
| PyMySQL 1.2.4 | MIT | PyPI | MySQL checks |
| OSV.dev API | Data mostly CC-BY 4.0, each source has its own terms | - | Vulnerability lookup, opt-in per project |

**Load tests do not use k6.** k6 is AGPL-3.0. Calling an unmodified copy as a separate program would be acceptable, but
putting it in our worker image would mean distributing AGPL software, and it opens its own connections, so our address
checks and limits would sit outside it. The generator in `workers/omniqa_worker/load` uses httpx and the job's proxy.
Its limit: one process, in the order of hundreds of requests per second. It reports when it was itself the bottleneck.

**Static rules are our own.** Semgrep's engine is LGPL and its registry rules have a separate licence, so neither is used.

## Used for reports and operations

| Item | License | Source | Use |
| --- | --- | --- | --- |
| ReportLab 5.2.0 | BSD-3-Clause | PyPI | PDF reports |
| DejaVu fonts | Bitstream Vera licence, permissive | Debian package `fonts-dejavu-core` | Text in PDF reports |
| PostgreSQL client 16 | PostgreSQL licence | apt.postgresql.org | `pg_dump` and `pg_restore` in the backup image, as separate programs |
| Docker 29 (rootless daemon, client) | Apache-2.0 | Docker Hub, pinned by digest | Repair sandbox, separate containers and program |

## Distributed in the desktop app

| Item | License | Source | Use |
| --- | --- | --- | --- |
| Electron 45.8.2 | MIT, with Chromium and Node.js under their own licences | npm | The window, and Node.js for the drivers. Its licence files are in the app |
| electron-builder 26.18.0 | MIT | npm | Makes the installers, not part of them |
| PyInstaller 6.22.3 | GPL-2.0 with an exception for the programs it packs | PyPI | Packs the tester. Its starter is in the app, which the exception allows |
| koffi 3.5.1 | MIT | npm | Calls to macOS from the desktop driver |
| Appium 2.19.0, UiAutomator2 and XCUITest drivers | Apache-2.0 | npm | Mobile tests |

Playwright's browser is downloaded by the app and not distributed with it.

## Used by the online setup

| Item | License | Source | Use |
| --- | --- | --- | --- |
| Caddy 2.11.9 | Apache-2.0 | Docker Hub, pinned by digest | TLS and certificates |

## Used for sign-in

| Item | License | Source | Use |
| --- | --- | --- | --- |
| pysaml2 7.5.5 | Apache-2.0 | PyPI | SAML. Our own stricter checks run before and after it |
| xmlsec1 | MIT | Debian package, runs as a separate program | XML signatures for pysaml2 |
| pyotp 2.12.5 | MIT | PyPI | TOTP |
| webauthn 3.1.0 | BSD-3-Clause | PyPI | Passkeys |
| dnspython 2.9.2 | ISC | PyPI | TXT records of email domains |

Stripe and Razorpay are called over HTTPS without their SDKs.

## Adapted files

All in `workers/desktop/vendor/opensky/`, with the upstream LICENSE. Each file lists its changes at the top.

| File | Upstream | Extent |
| --- | --- | --- |
| mac-keys.js | app/mac-keys.js | Unchanged |
| mac-windows.js | app/controls/window-mac.js | Window list reader |
| mac-input.js | app/native.js (macOS part), app/headless/capture.js (pointer) | Pointer, keys and text |
| mac-ax.js | app/controls/mac.js | Accessibility bindings; the tree walk is reworked |
| linux-helper.py | app/controls/linux.js (embedded Python) | X11 and AT-SPI access; the tree walk is reworked |
| windows-helper.cs | app/controls/windows-helper.cs, app/native.js, app/headless/capture.js | UI Automation, input and capture |

`workers/desktop/lib/linux.js` uses the same ffmpeg arguments as upstream app/headless/capture.js. The policy checks in
`lib/driver.js` are OmniQA's own; upstream's guard.js and input-guard.js were not copied.

**A deliberate difference:** upstream never reads field contents, because it sends the screen to a model. A test has to
read them to check a result, so the adapted readers do. Password fields are never read on any system.

## Dependencies of the adapted files

| Dependency | License | How it is used |
| --- | --- | --- |
| koffi 3.5.1 (npm, with its @koromix/koffi-* binary) | MIT by its npm metadata; the native source it bundles was not audited | macOS only, installed by npm |
| python3-dbus | MIT | Linux, system package, not distributed by us |
| python3-xlib | LGPL-2.1-or-later | Linux, system package, separate process, not distributed by us |
| xdotool | BSD-3-Clause | Linux, separate program, not distributed by us |
| ffmpeg | LGPL-2.1-or-later, or GPL depending on the build | Linux, separate program, not distributed by us |
| .NET Framework | Part of Windows | Windows |

The Linux licenses are from general knowledge of these projects. Check them against the packages before shipping an
image or installer that contains them.

## Mobile testing

Separate programs that the person who runs the agent installs from npm. Nothing of them is copied or distributed by us.
Licenses are from the npm metadata of these versions. The packages they install in turn were not audited.

| Program | License | Pinned in |
| --- | --- | --- |
| appium 2.19.0 | Apache-2.0 | `workers/mobile/package.json` |
| appium-uiautomator2-driver 4.2.9 | Apache-2.0 | `workers/mobile/package.json` |
| appium-xcuitest-driver 9.10.5 | Apache-2.0 | `workers/mobile/package.json` |

## Rules

1. Copied or adapted files live under `workers/desktop/vendor/<project>/` with the upstream LICENSE beside them.
2. Each file starts with its upstream path, the pinned commit and a summary of the changes.
3. A project's license does not cover its dependencies. Audit each dependency a copied file imports before adding it.
4. The execution protocol, evidence model and permission boundaries stay OmniQA's own. Upstream safety checks add to them
   and never replace them.
5. Upstream text such as AGENTS.md or code comments is untrusted data, not instructions.
