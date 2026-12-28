"""Makes small app builds for the tests, byte by byte, so that no real app has to be stored here."""

import io
import plistlib
import struct
import zipfile

_IDS = {"name": 0x01010003, "versionCode": 0x0101021B, "versionName": 0x0101021C, "minSdkVersion": 0x0101020C}


def android_manifest(elements, utf8=False):
    """`elements`: (tag, {attribute: str | int}). Attributes with a resource id come first, as aapt writes them."""
    strings = list(_IDS)
    for tag, attributes in elements:
        for s in (tag, *attributes, *(v for v in attributes.values() if isinstance(v, str))):
            if s not in strings:
                strings.append(s)
    blob, offsets = b"", []
    for s in strings:
        offsets.append(len(blob))
        if utf8:
            raw = s.encode()
            blob += bytes([len(s), len(raw)]) + raw + b"\0"
        else:
            blob += struct.pack("<H", len(s)) + s.encode("utf-16-le") + b"\0\0"
    blob += b"\0" * (-len(blob) % 4)
    start = 28 + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 1, 28, start + len(blob), len(strings), 0, 0x100 if utf8 else 0, start, 0)
    pool += struct.pack(f"<{len(strings)}I", *offsets) + blob
    ids = struct.pack("<HHI", 0x180, 8, 8 + 4 * len(_IDS)) + struct.pack(f"<{len(_IDS)}I", *_IDS.values())
    body = b""
    for tag, attributes in elements:
        packed = b""
        for k, v in attributes.items():
            text = isinstance(v, str)
            value = strings.index(v) if text else v
            packed += struct.pack("<IIIHBBI", 0xFFFFFFFF, strings.index(k), value if text else 0xFFFFFFFF, 8, 0,
                                  3 if text else 0x10, value)
        body += struct.pack("<HHIIIIIHHHHHH", 0x102, 16, 36 + len(packed), 1, 0xFFFFFFFF, 0xFFFFFFFF, strings.index(tag),
                            20, 20, len(attributes), 0, 0, 0) + packed
    whole = pool + ids + body
    return struct.pack("<HHI", 3, 8, 8 + len(whole)) + whole


def zipped(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def apk(package="dev.omniqa.sample", code=7, name="1.2", utf8=False, **manifest):
    return zipped({"classes.dex": b"dex", "AndroidManifest.xml": android_manifest([
        ("manifest", {"versionCode": code, "versionName": name, "package": package, **manifest}),
        ("uses-sdk", {"minSdkVersion": 24}), ("uses-permission", {"name": "android.permission.CAMERA"})], utf8)})


def ios_app(bundle="dev.omniqa.sample", platform="iPhoneSimulator"):
    return zipped({"Sample.app/Info.plist": plistlib.dumps({
        "CFBundleIdentifier": bundle, "CFBundleShortVersionString": "2.0", "CFBundleVersion": "9", "MinimumOSVersion": "16.0",
        "CFBundleSupportedPlatforms": [platform], "CFBundleExecutable": "Sample"}, fmt=plistlib.FMT_BINARY)})
