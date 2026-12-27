# Desktop driver

Runs `desktop.execute_scenario` jobs. `omniqa_worker/desktop/handler.py` interprets the scenario and starts
`main.js`, which controls the app over one JSON line per request (see `lib/server.js`).

**What it may touch.** Only processes it started itself from the environment's `allowed_apps`, and their children.
Before every pointer press, key and piece of text it checks that the app is in front and owns the window at that place.
Shortcuts that the operating system would take are refused. The worker's settings and tokens are not passed on.

**Emergency stop.** Move the mouse. The driver sends nothing after that and the job ends as cancelled. Cancelling the
run in OmniQA does the same, and so does ending the worker.

| System | Setup |
| --- | --- |
| Linux (X11) | `python3-dbus python3-xlib at-spi2-core xdotool ffmpeg` and a window manager |
| Windows | `npm run build-windows-helper` once |
| macOS | `npm install` once; allow Accessibility and Screen Recording for the program that runs the worker |

In a desktop scenario, targets use `role` and `name`, `test_id`, `label`, `text`, or `x`/`y` inside the window. CSS
selectors, web and HTTP steps are reported as blocked. `extract` takes `role=name`, for example `status=Total`.
