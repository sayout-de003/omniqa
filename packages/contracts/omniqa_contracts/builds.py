"""Reads what a mobile build says about itself. Used by the API at upload and by the worker before it installs.

A build is untrusted. Nothing in it is executed or unpacked to disk, and every size is checked before it is used.
"""

import io
import plistlib
import re
import struct
import zipfile
from dataclasses import dataclass, field

MAX_ENTRIES = 100_000
MAX_UNPACKED = 4 * 1024**3
MAX_METADATA = 8 * 1024**2
# Also the pattern of an Android package and an iOS bundle id everywhere else in the product.
APP_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)+$")


class BadBuild(ValueError):
    """The message is written for users."""


@dataclass
class BuildInfo:
    platform: str  # android | ios
    app_id: str
    version_name: str = ""
    version_code: str = ""
    min_os: str = ""
    permissions: list[str] = field(default_factory=list)
    executable: str = ""  # iOS: the process name, which its log lines carry


def read_build(data: bytes) -> BuildInfo:
    """The type is decided by the content. The file name and the MIME type are not looked at."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = _names(z)
            if "AndroidManifest.xml" in names:
                info = _android(_entry(z, "AndroidManifest.xml"))
            elif plists := [n for n in names if re.fullmatch(r"[^/]+\.app/Info\.plist", n)]:
                if len(plists) > 1:
                    raise BadBuild("The file has more than one .app. Zip one app at a time.")
                info = _ios(_entry(z, plists[0]))
            elif any(n.startswith("Payload/") for n in names):
                raise BadBuild("This is an .ipa for real iPhones. Upload a zipped .app that was built for the simulator.")
            elif "BundleConfig.pb" in names:
                raise BadBuild("This is an Android App Bundle, which a device cannot install. Upload an APK.")
            else:
                raise BadBuild("This is not an app build. Upload an APK, or a zipped .app that was built for the simulator.")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError):
        raise BadBuild("This is not an app build, or the file is damaged. Upload an APK or a zipped .app.") from None
    if len(info.app_id) > 200 or not APP_ID.match(info.app_id):
        raise BadBuild("The build has no valid package or bundle id.")
    return info


def _names(z: zipfile.ZipFile) -> set[str]:
    items = z.infolist()
    if len(items) > MAX_ENTRIES or sum(i.file_size for i in items) > MAX_UNPACKED:
        raise BadBuild("The build is too large when it is unpacked.")
    for i in items:
        if i.filename.startswith(("/", "\\")) or ".." in re.split(r"[/\\]", i.filename) or "\0" in i.filename:
            raise BadBuild("The build has a file name that points outside the archive.")
        if i.external_attr >> 28 == 0xA:  # a symbolic link; frameworks for macOS have them, simulator apps do not need them
            raise BadBuild("The build has symbolic links. Zip the .app without them.")
    names = [i.filename for i in items]
    if len(set(names)) != len(names):  # two manifests: the reader and the device could choose different ones
        raise BadBuild("The build has two files with the same name.")
    return set(names)


def _entry(z: zipfile.ZipFile, name: str) -> bytes:
    with z.open(name) as f:
        data = f.read(MAX_METADATA + 1)
    if len(data) > MAX_METADATA:
        raise BadBuild("The build's manifest is too large.")
    return data


# ---------------------------------------------------------------- iOS
def _ios(raw: bytes) -> BuildInfo:
    try:
        info = plistlib.loads(raw)  # refuses entity declarations
    except Exception:  # noqa: BLE001 - the parser raises many types for damaged input
        info = None
    if not isinstance(info, dict):
        raise BadBuild("The app's Info.plist cannot be read.")
    platforms = info.get("CFBundleSupportedPlatforms") or []
    if "iPhoneSimulator" not in platforms:
        raise BadBuild("This app was not built for the iOS simulator. Build it with an iphonesimulator SDK.")
    return BuildInfo("ios", *(_text(info.get(k)) for k in ("CFBundleIdentifier", "CFBundleShortVersionString",
                                                           "CFBundleVersion", "MinimumOSVersion")),
                     executable=_text(info.get("CFBundleExecutable")))


def _text(v: object) -> str:
    return str(v)[:200] if isinstance(v, str | int | float) else ""


# ---------------------------------------------------------------- Android binary XML
_STRINGS, _START, _RESOURCES = 0x0001, 0x0102, 0x0180
_ATTRIBUTES = {0x01010003: "name", 0x0101021B: "versionCode", 0x0101021C: "versionName", 0x0101020C: "minSdkVersion"}


def _android(raw: bytes) -> BuildInfo:
    try:
        elements = list(_elements(raw))
    except (struct.error, IndexError, UnicodeDecodeError, ValueError):
        raise BadBuild("The app's AndroidManifest.xml cannot be read.") from None
    manifest = next((a for tag, a in elements if tag == "manifest"), None)
    if manifest is None:
        raise BadBuild("The app's AndroidManifest.xml has no manifest element.")
    if "split" in manifest:
        raise BadBuild("This APK is one part of a split app. Upload a universal APK.")
    sdk = next((a for tag, a in elements if tag == "uses-sdk"), {})
    permissions = {a.get("name", "") for tag, a in elements if tag == "uses-permission"} - {""}
    return BuildInfo("android", manifest.get("package", "")[:201], manifest.get("versionName", "")[:200],
                     manifest.get("versionCode", ""), sdk.get("minSdkVersion", ""),
                     sorted(p[:200] for p in permissions)[:200])


def _elements(raw: bytes):
    """(tag, attributes) of every element. References to resources are left out, for example a versionName from
    strings.xml, because only the device can resolve them."""
    kind, header, size = struct.unpack_from("<HHI", raw, 0)
    if kind != 0x0003:
        raise ValueError("not binary XML")
    strings: list[str] = []
    ids: tuple[int, ...] = ()
    at, end = header, min(size, len(raw))
    while at + 8 <= end:
        kind, header, size = struct.unpack_from("<HHI", raw, at)
        if size < 8 or at + size > end:
            raise ValueError("bad chunk")
        if kind == _STRINGS and not strings:
            strings = _pool(raw[at:at + size], header)
        elif kind == _RESOURCES:
            ids = struct.unpack_from(f"<{(size - header) // 4}I", raw, at + header)
        elif kind == _START:
            body = at + header
            name, start, width, count = struct.unpack_from("<4xIHHH", raw, body)
            attributes = {}
            for i in range(count):
                _, key, text, _, _, type_, value = struct.unpack_from("<IIIHBBI", raw, body + start + i * width)
                # The resource id decides, as on the device: the name itself can be blank or false.
                label = _ATTRIBUTES.get(ids[key]) if key < len(ids) else strings[key]
                if label is None:
                    continue
                if type_ == 0x03:
                    attributes[label] = strings[value if text == 0xFFFFFFFF else text]
                elif 0x10 <= type_ <= 0x1F:
                    attributes[label] = str(value)
            yield strings[name], attributes
        at += size


def _pool(chunk: bytes, header: int) -> list[str]:
    count, _, flags, start, _ = struct.unpack_from("<5I", chunk, 8)
    if count * 4 > len(chunk):
        raise ValueError("bad string pool")
    utf8 = bool(flags & 0x100)
    out = []
    for offset in struct.unpack_from(f"<{count}I", chunk, header):
        at = start + offset
        if utf8:
            at += 2 if chunk[at] & 0x80 else 1  # length in characters, not needed
            length = chunk[at]
            at += 1
            if length & 0x80:
                length = (length & 0x7F) << 8 | chunk[at]
                at += 1
        else:
            (length,) = struct.unpack_from("<H", chunk, at)
            at += 2
            if length & 0x8000:
                length = (length & 0x7FFF) << 16 | struct.unpack_from("<H", chunk, at)[0]
                at += 2
            length *= 2
        text = chunk[at:at + length]
        if len(text) != length:
            raise ValueError("bad string")
        # Modified UTF-8 can hold lone surrogates; such a string is never an id we use.
        out.append(text.decode("utf-8" if utf8 else "utf-16-le", "replace"))
    return out
