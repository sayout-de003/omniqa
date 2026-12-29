# Mobile sample apps

Tiny apps for OmniQA's own tests. They are not part of the product.

## Android

It has three deliberate defects:

1. "Crash" throws an exception.
2. "Help" does nothing.
3. The text in "Your name" is lost when the device is turned.

`.github/workflows/mobile.yml` builds it with Gradle 8.11.1 (pinned with its checksum) and the Android Gradle plugin
8.7.3, and tests it on an emulator. The Gradle wrapper program itself is a binary, so it is not stored here; with Gradle
8.11.1 installed, run `gradle assembleDebug` in `android/`.

## iOS

One Swift file. The workflow compiles it for the simulator without an Xcode project. "Crash" ends it on purpose.
The iOS job is started by hand, because macOS minutes cost ten times as much.
