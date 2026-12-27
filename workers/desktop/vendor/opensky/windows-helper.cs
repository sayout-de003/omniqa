// Upstream: saadkamal/opensky app/controls/windows-helper.cs at 750e35a77b5ab84864f2268a798d408f5f34c7a8 (MIT, see LICENSE). The input part
// follows app/native.js, the capture part app/headless/capture.js.
// Changes: a test needs the text under test, so this reads names, automation ids and field values, which upstream
// never does. Password fields are still never read. Covers the top-level windows of the given processes; reports the
// foreground process, the process at a point and child processes; sends pointer and keyboard input; drops
// InvokePattern presses. Same line protocol as linux-helper.py.
using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows.Automation;
using Rect = System.Windows.Rect;

static class Native {
  public struct Pixel { public int x, y; }
  public struct Box { public int left, top, right, bottom; }
  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
  public struct ProcessEntry {
    public uint size, usage, pid; public IntPtr heap; public uint module, threads, parent; public int priority; public uint flags;
    [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string file;
  }
  public struct Mouse { public int dx, dy; public uint data, flags, time; public IntPtr extra; }
  public struct Keyboard { public ushort code, scan; public uint flags, time; public IntPtr extra; }
  [StructLayout(LayoutKind.Explicit)]
  public struct Union { [FieldOffset(0)] public Mouse mouse; [FieldOffset(0)] public Keyboard keyboard; }
  public struct Input { public uint type; public Union data; }
  public delegate bool EachWindow(IntPtr window, IntPtr data);

  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr window);
  [DllImport("user32.dll")] public static extern int GetWindowThreadProcessId(IntPtr window, out int pid);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr window);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr window);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EachWindow each, IntPtr data);
  [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
  [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr context);
  [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr window, int flags);
  [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(Pixel point);
  [DllImport("user32.dll")] public static extern bool GetCursorPos(out Pixel point);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern int GetSystemMetrics(int index);
  [DllImport("user32.dll", SetLastError = true)] public static extern uint SendInput(uint count, Input[] inputs, int size);
  [DllImport("user32.dll")] public static extern uint MapVirtualKey(uint code, uint kind);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr window, StringBuilder text, int max);
  [DllImport("dwmapi.dll")] public static extern int DwmGetWindowAttribute(IntPtr window, int attribute, out Box box, int size);
  [DllImport("kernel32.dll")] public static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
  [DllImport("kernel32.dll", CharSet = CharSet.Unicode, EntryPoint = "Process32FirstW")] public static extern bool First(IntPtr snapshot, ref ProcessEntry entry);
  [DllImport("kernel32.dll", CharSet = CharSet.Unicode, EntryPoint = "Process32NextW")] public static extern bool Next(IntPtr snapshot, ref ProcessEntry entry);
  [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr handle);
}

public static class Helper {
  const int Limit = 1500, Budget = 3000;
  static readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 64 << 20 };

  static int Owner(IntPtr window) {
    int pid;
    return window != IntPtr.Zero && Native.GetWindowThreadProcessId(window, out pid) != 0 ? pid : 0;
  }
  static HashSet<int> Pids(Dictionary<string, object> request) {
    return new HashSet<int>(((IEnumerable)request["pids"]).Cast<object>().Select(Convert.ToInt32));
  }
  static Dictionary<string, object> Frame(IntPtr window) {
    // GetWindowRect includes the invisible borders that resize a window. DWM reports the frame that people see.
    Native.Box b;
    if (Native.DwmGetWindowAttribute(window, 9 /* EXTENDED_FRAME_BOUNDS */, out b, Marshal.SizeOf(typeof(Native.Box))) != 0)
      throw new InvalidOperationException("no frame");
    return new Dictionary<string, object> { { "x", b.left }, { "y", b.top }, { "width", b.right - b.left }, { "height", b.bottom - b.top } };
  }
  static object Front() {
    var window = Native.GetForegroundWindow();
    int pid = Owner(window);
    if (pid == 0 || Native.IsIconic(window)) return null;
    var title = new StringBuilder(512);
    Native.GetWindowText(window, title, title.Capacity);
    return new Dictionary<string, object> { { "pid", pid }, { "window", window.ToInt64().ToString() }, { "title", title.ToString() }, { "frame", Frame(window) } };
  }
  static List<IntPtr> Windows(HashSet<int> pids) {
    var found = new List<IntPtr>(); // Front to back.
    Native.EnumWindows((window, _) => {
      if (Native.IsWindowVisible(window) && !Native.IsIconic(window) && pids.Contains(Owner(window))) found.Add(window);
      return true;
    }, IntPtr.Zero);
    return found;
  }
  static object Tree(HashSet<int> roots) {
    var parents = new List<KeyValuePair<int, int>>();
    var handle = Native.CreateToolhelp32Snapshot(2 /* PROCESS */, 0);
    try {
      var e = new Native.ProcessEntry { size = (uint)Marshal.SizeOf(typeof(Native.ProcessEntry)) };
      for (bool ok = Native.First(handle, ref e); ok; ok = Native.Next(handle, ref e))
        parents.Add(new KeyValuePair<int, int>((int)e.pid, (int)e.parent));
    } finally { Native.CloseHandle(handle); }
    var all = new HashSet<int>(roots);
    for (int before = 0; before != all.Count;) {
      before = all.Count;
      foreach (var p in parents) if (p.Key != 0 && all.Contains(p.Value)) all.Add(p.Key);
    }
    return all.ToArray();
  }

  static string Role(ControlType t) {
    if (t == ControlType.Button || t == ControlType.SplitButton) return "button";
    if (t == ControlType.Hyperlink) return "link";
    if (t == ControlType.CheckBox) return "checkbox";
    if (t == ControlType.TabItem) return "tab";
    if (t == ControlType.RadioButton) return "radio";
    if (t == ControlType.MenuItem) return "menuitem";
    if (t == ControlType.ListItem || t == ControlType.TreeItem) return "listitem";
    if (t == ControlType.Edit || t == ControlType.Document) return "textbox";
    if (t == ControlType.ComboBox) return "combobox";
    if (t == ControlType.Spinner) return "spinbutton";
    if (t == ControlType.Slider) return "slider";
    if (t == ControlType.Text) return "text";
    if (t == ControlType.Image) return "img";
    if (t == ControlType.DataItem) return "row";
    if (t == ControlType.StatusBar) return "status";
    if (t == ControlType.Window) return "window";
    return null;
  }
  static string Cut(string s, int max) { return s == null ? "" : s.Length > max ? s.Substring(0, max) : s; }

  static Dictionary<string, object> Read(AutomationElement element, string role) {
    var info = element.Current;
    Rect box = info.BoundingRectangle;
    if (info.IsOffscreen || box.IsEmpty || Double.IsInfinity(box.X) || box.Width < 1 || box.Height < 1) return null;
    var c = new Dictionary<string, object> {
      { "id", String.Join(".", element.GetRuntimeId()) }, { "role", role }, { "name", Cut(info.Name, 300).Trim() },
      { "enabled", info.IsEnabled }, { "focused", info.HasKeyboardFocus },
      { "x", box.X }, { "y", box.Y }, { "width", box.Width }, { "height", box.Height }
    };
    if (!String.IsNullOrEmpty(info.AutomationId)) c["test_id"] = Cut(info.AutomationId, 300);
    if (info.IsPassword) { c["secure"] = true; return c; }
    // Ignore UIA defaults. A missing pattern must never look like "off".
    var toggle = element.GetCurrentPropertyValue(TogglePattern.ToggleStateProperty, true);
    if (toggle is ToggleState && (ToggleState)toggle != ToggleState.Indeterminate) c["checked"] = (ToggleState)toggle == ToggleState.On;
    else if (role == "radio" || role == "tab") {
      var selected = element.GetCurrentPropertyValue(SelectionItemPattern.IsSelectedProperty, true) as bool?;
      if (selected.HasValue) c["checked"] = selected.Value;
    }
    if (role == "textbox" || role == "combobox" || role == "spinbutton" || role == "slider") {
      var value = element.GetCurrentPropertyValue(ValuePattern.ValueProperty, true) as string;
      object pattern;
      if (value == null && element.TryGetCurrentPattern(TextPattern.Pattern, out pattern))
        value = ((TextPattern)pattern).DocumentRange.GetText(10000);
      if (value != null) c["value"] = Cut(value, 10000);
    }
    return c;
  }
  static object Snapshot(HashSet<int> pids) {
    var windows = Windows(pids);
    if (windows.Count == 0) return null;
    var timer = Stopwatch.StartNew();
    var walker = TreeWalker.ControlViewWalker;
    var queue = new Queue<AutomationElement>();
    var controls = new List<object>();
    var ids = new HashSet<string>();
    bool truncated = false;
    foreach (var w in windows) queue.Enqueue(AutomationElement.FromHandle(w));
    for (int seen = 0; queue.Count > 0; seen++) {
      if (seen >= Limit || timer.ElapsedMilliseconds > Budget) { truncated = true; break; }
      var element = queue.Dequeue();
      try {
        var info = element.Current;
        if (info.ProcessId != 0 && !pids.Contains(info.ProcessId)) continue;
        var role = Role(info.ControlType);
        var c = role == null ? null : Read(element, role);
        if (c != null && ids.Add((string)c["id"])) controls.Add(c);
        if (info.IsPassword) continue;
        for (var child = walker.GetFirstChild(element); child != null; child = walker.GetNextSibling(child)) {
          if (queue.Count > Limit) { truncated = true; break; }
          queue.Enqueue(child);
        }
      } catch (ElementNotAvailableException) {
        // Apps change while they're being read. A control that has just gone is really gone.
      } catch (Exception) {
        truncated = true; // Unread, so nothing can be said to be absent.
      }
    }
    return new Dictionary<string, object> { { "controls", controls }, { "truncated", truncated } };
  }

  static void Send(params Native.Input[] inputs) {
    if (Native.SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(Native.Input))) != inputs.Length)
      throw new InvalidOperationException("Windows blocked input to this window.");
  }
  static Native.Input Button(uint flags) {
    return new Native.Input { type = 0, data = new Native.Union { mouse = new Native.Mouse { flags = flags } } };
  }
  static void Click() {
    // With swapped mouse buttons, Windows also swaps what a program sends.
    bool swapped = Native.GetSystemMetrics(23) != 0;
    Send(Button(swapped ? 8u : 2u), Button(swapped ? 16u : 4u));
  }
  static readonly HashSet<int> extended = new HashSet<int> { 33, 34, 35, 36, 37, 38, 39, 40, 46 };
  static Native.Input Key(int code, bool down, bool unicode) {
    uint flags = (unicode ? 4u : extended.Contains(code) ? 1u : 0u) | (down ? 0u : 2u);
    return new Native.Input { type = 1, data = new Native.Union { keyboard = new Native.Keyboard {
      code = unicode ? (ushort)0 : (ushort)code,
      scan = unicode ? (ushort)code : (ushort)Native.MapVirtualKey((uint)code, 0), flags = flags } } };
  }
  static void Press(int[] codes) {
    // One call, so that nothing can come between a modifier and its release.
    Send(codes.Select(c => Key(c, true, false)).Concat(codes.Reverse().Select(c => Key(c, false, false))).ToArray());
  }
  static string Capture(Dictionary<string, object> r) {
    int x = Convert.ToInt32(r["x"]), y = Convert.ToInt32(r["y"]), w = Convert.ToInt32(r["width"]), h = Convert.ToInt32(r["height"]);
    using (var bitmap = new Bitmap(w, h)) using (var g = Graphics.FromImage(bitmap)) using (var o = new MemoryStream()) {
      g.CopyFromScreen(x, y, 0, 0, bitmap.Size);
      bitmap.Save(o, ImageFormat.Png);
      return Convert.ToBase64String(o.ToArray());
    }
  }

  static object Answer(Dictionary<string, object> r) {
    switch ((string)r["op"]) {
      case "check": return AutomationElement.RootElement != null;
      case "front": return Front();
      case "tree": return Tree(Pids(r));
      case "snapshot": return Snapshot(Pids(r));
      case "owner_at": {
        var window = Native.WindowFromPoint(new Native.Pixel { x = Convert.ToInt32(r["x"]), y = Convert.ToInt32(r["y"]) });
        return Owner(Native.GetAncestor(window, 2 /* GA_ROOT */));
      }
      case "activate": {
        var windows = Windows(Pids(r));
        return windows.Count > 0 && Native.SetForegroundWindow(windows[0]);
      }
      case "pointer": {
        Native.Pixel p;
        if (!Native.GetCursorPos(out p)) throw new Win32Exception();
        return new Dictionary<string, object> { { "x", p.x }, { "y", p.y } };
      }
      case "move": return Native.SetCursorPos(Convert.ToInt32(r["x"]), Convert.ToInt32(r["y"]));
      case "click": Click(); return true;
      case "type": foreach (char c in (string)r["text"]) Send(Key(c, true, true), Key(c, false, true)); return true;
      case "press": Press(((IEnumerable)r["codes"]).Cast<object>().Select(Convert.ToInt32).ToArray()); return true;
      case "capture": return Capture(r);
      default: throw new InvalidOperationException("Unknown request");
    }
  }

  [MTAThread]
  public static int Main() {
    // PER_MONITOR_AWARE_V2 keeps hit tests, input and pictures in the same physical pixels.
    if (!Native.SetProcessDpiAwarenessContext(new IntPtr(-4))) Native.SetThreadDpiAwarenessContext(new IntPtr(-4));
    var writer = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true };
    var reader = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false));
    for (string line = reader.ReadLine(); line != null; line = reader.ReadLine()) {
      var request = json.Deserialize<Dictionary<string, object>>(line);
      var reply = new Dictionary<string, object> { { "id", request["id"] } };
      try {
        reply["result"] = Answer(request);
        reply["ok"] = true;
      } catch (Exception error) {
        reply["ok"] = false;
        reply["error"] = error.GetType().Name; // The message could quote the app.
      }
      writer.WriteLine(json.Serialize(reply));
    }
    return 0;
  }
}
