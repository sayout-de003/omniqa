# The OmniQA app for Mac and Windows

A window with the dashboard of an OmniQA server, and the local agent (`omniqa agent`) that tests on this computer. The
person's own Claude Code can be connected with one button. Everything goes through the server's API.

| Who | Does |
| --- | --- |
| Claude Code of the person | Thinks: reads the application, writes tests, explains bugs. Through MCP (`docs/AI_AGENT.md`) |
| This app | Acts: opens a browser of its own, clicks and types, controls apps the person added, shows it live |
| The server | API and load tests on sites it can reach, code intelligence, history, reports |

## What a person does

1. Install the app, enter the server's address if it is not built in, and sign in.
2. Under **This computer**, connect the computer. A browser of about 200 MB is downloaded once. Connect Claude Code there too.
3. Under **Test an app**, enter a name, then an address, or drop in a program, an `.apk` or a zipped iPhone simulator `.app`.
   Test login, notes and the source folder are optional.
4. Start, and watch under **Live** on the page of the run. *Take over* lets the person click and type; the test waits.

## Rules it keeps

- The page comes from a server, so it is not trusted with the computer. It can only ask for what `apps/desktop/preload.js`
  lists. Folders and programs are picked by hand, and permissions are confirmed in dialogs of the system.
- Claude Code is found, told about OmniQA once, and opened in a terminal. The app never signs anybody in to Claude, never
  sees that sign-in and never runs Claude in the background. Anthropic does not allow products to offer Claude.ai sign-in or
  to route work through people's subscriptions: <https://code.claude.com/docs/en/legal-and-compliance>.
- Secrets are encrypted with the key store of the system. The key for Claude Code is in a file only that person can read.
- Forms, security and load tests need proof that the site is the person's (`Connections`, `Ownership`).

## Build

GitHub Actions, workflow **Desktop app**. A push builds for Windows. Started by hand it also builds for Macs with Apple and
Intel chips, and can put the server's address into the app. The installers are artifacts of the run. By hand on the system
that the installer is for:

```sh
pip install -c infrastructure/constraints.txt -e '.[worker]' pyinstaller==6.22.3
pyinstaller --distpath apps/desktop/agent/dist --workpath apps/desktop/agent/work apps/desktop/agent/omniqa-agent.spec
(cd workers/desktop && npm install)     # Windows also: npm run build-windows-helper
(cd workers/mobile && npm install)
cd apps/desktop && npm install && npm run stage && npm run dist
```

To offer them for download: `python3 infrastructure/online.py apps <folder with the installers>` on the server.

## Limits

- **Not signed.** That needs an Apple account and a Windows certificate. Both systems warn at the first start; the page
  *This computer* says what to do. After an update macOS can ask for Accessibility and Screen Recording again.
- There is no automatic update.
- Exploring a desktop app skips controls whose name suggests a risk, such as Save, Delete, Send or Sign in. Names in other
  languages than English are not recognised. Do not point it at an app with data you cannot lose.
- Desktop tests move the real pointer. Moving the mouse stops a test. Only one test runs at a time.
- Android needs Android Studio. iPhone needs a Mac with Xcode, works with simulators only, and **has never been run**.
- Take-over works in browser tests, not in desktop and mobile apps. It cannot outlast the test's time budget plus four minutes.
