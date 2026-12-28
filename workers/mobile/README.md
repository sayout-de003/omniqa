# Mobile driver

OmniQA tests Android and iOS apps through Appium 2 with the UiAutomator2 and XCUITest drivers. All three are Apache-2.0.
They run as a separate process that the worker starts for each job and stops afterwards. It listens on 127.0.0.1 only.

## Set up

    cd workers/mobile
    npm install --omit=optional     # Android
    npm install                     # Android and iOS (macOS only)
    omniqa agent --mobile

| For | You need |
| --- | --- |
| Both | Node.js 20 or later |
| Android | Android SDK platform tools, Java 17, `ANDROID_HOME`, and an emulator or a device with USB debugging |
| iOS | macOS with Xcode and an installed simulator. Real iPhones are not supported |
| iOS video | `ffmpeg` |
| iOS permission steps | `applesimutils` |

## What it does to a device

- It works only with apps on the environment's list of allowed apps, and with the system's permission questions.
- With an uploaded build, the app is removed before the test, installed, and removed again afterwards. **Its data on the
  device is lost.** An app that is only marked as "already on the device" is stopped, and its data stays.
- The network is switched on again and the screen is turned upright after each test.
- On Android, Appium leaves its own helper apps on the device ("Appium Settings" and the UiAutomator2 server).
- The app's own network traffic does not pass through OmniQA's filtering proxy. Use a test device.
- One worker uses one device. Give each worker on the same computer its own device.

`OMNIQA_APPIUM` can point to another `appium` program of version 2. `OMNIQA_NODE` can point to another Node.js.
