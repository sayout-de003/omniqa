"""Page audits: accessibility, visual comparison, security headers, performance and layout."""

import io
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.discovery import Observation
from omniqa_contracts.enums import EvidenceLevel, EvidenceType, Severity
from PIL import Image, ImageChops, ImageFilter
from playwright.sync_api import Error as PlaywrightError

from ..common import absolute, route_of
from ..errors import EnvironmentFailure, PolicyBlocked
from ..runtime import JobContext
from .dom import LAYOUT, VITALS, VITALS_INIT
from .login import dismiss_consent, login
from .session import BrowserSession, is_crash

IMPACT = {"critical": Severity.HIGH, "serious": Severity.MEDIUM, "moderate": Severity.LOW, "minor": Severity.INFO}
CHANGED_SHARE = 0.001  # of the page's pixels
# "Poor" thresholds of the published Core Web Vitals, plus a TTFB of 1.8 s.
LIMITS = {"lcp_ms": 4000, "cls": 0.25, "ttfb_ms": 1800}


@cache
def axe_source() -> str:
    return (Path(__file__).parent.parent / "vendor/axe/axe.min.js").read_text()


class Auditor:
    def __init__(self, ctx: JobContext, s: BrowserSession):
        self.ctx, self.s = ctx, s
        self.role = ctx.input.role or "guest"
        self.found: dict[str, Observation] = {}
        self.metrics: dict[str, Any] = {}

    def note(self, kind: str, key: str, title: str, detail: str, severity: Severity, evidence: list[str | None] = (),
             level: EvidenceLevel = EvidenceLevel.RUNTIME, **data: Any) -> None:
        if key in self.found:
            pages = self.found[key].data.setdefault("also_on", [])
            if self.s.page.url not in pages and self.s.page.url != self.found[key].page_url:
                pages.append(self.s.page.url)
            return
        viewport = f"{self.s.viewport[0]}x{self.s.viewport[1]}"
        self.found[key] = Observation(
            key=key, kind=kind, title=title[:300], detail=detail[:2000], page_url=self.s.page.url, role=self.role,
            severity=severity, evidence_level=level, evidence_ids=[e for e in evidence if e],
            reproduction=([f"Sign in as {self.role}"] if self.role != "guest" else [])
            + [f"Open {self.s.page.url} at {viewport}"], data={"viewport": viewport, **data})

    def page(self, url: str, first_viewport: bool) -> None:
        checks, s = self.ctx.input.checks, self.s
        s.goto(url)
        dismiss_consent(s)
        route = route_of(url)
        landed = route_of(s.page.url)
        if landed != route:  # for example a login page: auditing it under the wrong name would mislead
            self.ctx.event("audit.redirected", f"{route} leads to {landed}")
            self.metrics.setdefault(route, {})["redirected_to"] = landed
            return
        if s.document is None or s.document.status >= 400:
            self.metrics.setdefault(route, {})["status"] = s.document.status if s.document else None
            return
        if first_viewport:
            if "performance" in checks:
                self.performance(url, route)
            if "security_headers" in checks:
                self.headers()
            if "accessibility" in checks:
                self.accessibility(route)
        if "layout" in checks:
            self.layout(route)
        if "visual" in checks:
            self.visual(url, route)

    # ---- performance
    def performance(self, url: str, route: str) -> None:
        self.s.page.wait_for_timeout(500)
        m = self.s.page.evaluate(VITALS)
        over = [k for k, limit in LIMITS.items() if (m.get(k) or 0) > limit]
        if over:  # one slow load can be chance: the better of two counts
            self.s.goto(url)
            self.s.page.wait_for_timeout(500)
            again = self.s.page.evaluate(VITALS)
            for k in LIMITS:
                if m.get(k) is not None and again.get(k) is not None:
                    m[k] = min(m[k], again[k])
            over = [k for k, limit in LIMITS.items() if (m.get(k) or 0) > limit]
        # INP needs real user input, so it is reported as not measured instead of estimated.
        self.metrics[route] = {**m, "inp_ms": None}
        if over:
            shown = ", ".join(f"{k} {m[k]:.2f} (limit {LIMITS[k]})" for k in over)
            shift = over == ["cls"]
            self.note("layout_shift" if shift else "slow_page", f"{'layout_shift' if shift else 'slow_page'}:{route}",
                      f"{route} {'moves while it loads' if shift else 'loads slowly'}", shown, Severity.MEDIUM,
                      metrics=m, route=route)

    # ---- security headers
    def headers(self) -> None:
        h = {k.lower(): v for k, v in self.s.document.headers.items()}
        p = urlsplit(self.s.document.url)
        origin, csp = f"{p.scheme}://{p.netloc}", h.get("content-security-policy", "")
        missing = [
            ("content-security-policy", not csp, Severity.LOW, "limits which scripts may run"),
            ("x-content-type-options", h.get("x-content-type-options", "").lower() != "nosniff", Severity.LOW,
             "stops browsers from guessing content types"),
            ("x-frame-options", "x-frame-options" not in h and "frame-ancestors" not in csp, Severity.MEDIUM,
             "stops other sites from framing the page (clickjacking)"),
            ("referrer-policy", "referrer-policy" not in h, Severity.INFO, "limits what other sites learn from links"),
            ("strict-transport-security", p.scheme == "https" and "strict-transport-security" not in h, Severity.LOW,
             "keeps browsers on https"),
        ]
        for name, absent, severity, why in missing:
            if absent:
                self.note("missing_header", f"missing_header:{origin}:{name}", f"The {name} header is missing",
                          f"This header {why}.", severity, level=EvidenceLevel.DETERMINISTIC, header=name)
        for c in self.s.context.cookies():
            if not any(w in c["name"].lower() for w in ("sess", "auth", "token", "sid", "jwt")) or "csrf" in c["name"].lower():
                continue
            flaws = [n for n, bad in (("HttpOnly", not c.get("httpOnly")), ("Secure", p.scheme == "https" and not c.get("secure")))
                     if bad]
            if flaws:
                self.note("insecure_cookie", f"insecure_cookie:{origin}:{c['name']}",
                          f"The cookie {c['name']} is set without {' and '.join(flaws)}",
                          "A script or an unencrypted connection could read the session.", Severity.MEDIUM,
                          level=EvidenceLevel.DETERMINISTIC, cookie=c["name"], missing=flaws)

    # ---- accessibility
    def accessibility(self, route: str) -> None:
        page = self.s.page
        page.add_script_tag(content=axe_source())
        report = page.evaluate("""() => axe.run(document, { resultTypes: ['violations', 'incomplete'],
          runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice'] })
          .then(r => ({ version: r.testEngine.version, violations: r.violations, incomplete: r.incomplete.map(i => ({ id: i.id, nodes: i.nodes.length })) }))""")
        evidence = self.ctx.upload_json(EvidenceType.AXE_REPORT, report, f"axe report of {route}",
                                        extra={"url": page.url})
        self.metrics.setdefault(route, {})["axe"] = {"violations": len(report["violations"]),
                                                     "needs_review": len(report["incomplete"])}
        for v in report["violations"]:
            criteria = [t for t in v["tags"] if t.startswith("wcag") and t[4:].isdigit()]
            nodes = v["nodes"]
            severity = IMPACT.get(v.get("impact") or "minor", Severity.LOW)
            if "best-practice" in v["tags"]:
                severity = Severity.INFO
            self.note("axe_violation", f"axe_violation:{route}:{v['id']}", f"{v['help']} ({route})",
                      f"{len(nodes)} element(s), for example {nodes[0]['html'][:300]}. {nodes[0].get('failureSummary', '')}",
                      severity, [evidence], EvidenceLevel.DETERMINISTIC, rule=v["id"], wcag=criteria,
                      help_url=v["helpUrl"], selectors=[str(n["target"][0]) for n in nodes[:10]], count=len(nodes))

    # ---- layout
    def layout(self, route: str) -> None:
        m, view = self.s.page.evaluate(LAYOUT), f"{self.s.viewport[0]}x{self.s.viewport[1]}"
        problems = []
        if m["overflow"] > 4:
            problems.append(("horizontal_overflow", f"{route} scrolls sideways at {view}",
                             f"The content is {m['overflow']} px too wide. Widest: {'; '.join(m['wide'])}", Severity.LOW, m["wide"]))
        if m["covered"]:
            problems.append(("covered_control", f"A control on {route} is covered at {view}",
                             "; ".join(f"{a} is under {b}" for a, b in m["covered"]), Severity.MEDIUM, m["covered"]))
        if m["clipped"]:
            problems.append(("clipped_text", f"Text is cut off on {route} at {view}", "; ".join(m["clipped"]),
                             Severity.LOW, m["clipped"]))
        images = [u for u in m["broken_images"] if self.s.in_scope(u)]
        for src in images:
            self.note("broken_image", f"broken_image:{route_of(src)}", f"Image does not load on {route}", src,
                      Severity.LOW, [self.s.screenshot(f"Broken image on {route}")])
        for kind, title, detail, severity, elements in problems:
            self.note(kind, f"{kind}:{route}:{view}", title, detail, severity, [self.s.screenshot(title)], elements=elements)

    # ---- visual
    def visual(self, url: str, route: str) -> None:
        view = f"{self.s.viewport[0]}x{self.s.viewport[1]}"
        self.s.page.evaluate("() => { scrollTo(0, 0); return document.fonts.ready.then(() => true); }")
        now = self.s.capture(self.ctx.input.mask_selectors, full_page=True)
        if now is None:
            return
        about = {"url": url, "viewport": view, "role": self.role}
        current = self.ctx.upload(EvidenceType.SCREENSHOT, now, "image/png", f"{route} at {view}",
                                  extra={**about, "baseline_candidate": True})
        known = self.ctx.input.baselines
        baseline = known.get(f"{url}|{view}") or known.get(f"{urlsplit(url).path}|{view}")
        if baseline is None:
            return
        share, regions, picture = compare_images(self.ctx.download(baseline), now)
        self.metrics.setdefault(route, {})[f"visual_change_{view}"] = round(share, 5)
        if share <= CHANGED_SHARE:
            return
        diff = self.ctx.upload(EvidenceType.VISUAL_DIFF, picture, "image/png", f"Changes on {route} at {view}", extra=about)
        self.note("visual_diff", f"visual_diff:{route}:{view}", f"{route} looks different at {view}",
                  f"{share:.2%} of the page differs from the approved baseline.",
                  Severity.MEDIUM if share > 0.05 else Severity.LOW, [diff, current, baseline],
                  changed_share=share, regions=regions, current_evidence_id=current, baseline_evidence_id=baseline)


def compare_images(before: bytes, after: bytes) -> tuple[float, list[list[int]], bytes]:
    """(changed share, changed boxes, picture with the changes in red). Isolated pixels, which font smoothing
    causes, are ignored."""
    a, b = (Image.open(io.BytesIO(x)).convert("RGB") for x in (before, after))
    size = (max(a.width, b.width), max(a.height, b.height))
    pads = [Image.new("RGB", size, "white") for _ in range(2)]
    pads[0].paste(a)
    pads[1].paste(b)
    channels = ImageChops.difference(*pads).split()
    strongest = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    changed = strongest.point(lambda v: 255 if v > 32 else 0)
    # Keep a pixel when at least 3 of the 9 around it changed. Eroding instead would erase thin text strokes.
    crowded = changed.filter(ImageFilter.Kernel((3, 3), [1] * 9, scale=9)).point(lambda v: 255 if v >= 84 else 0)
    mask = ImageChops.darker(changed, crowded)
    share = mask.histogram()[255] / (size[0] * size[1])
    step, boxes = 100, []
    for top in range(0, size[1], step):
        band = mask.crop((0, top, size[0], min(top + step, size[1]))).getbbox()
        if not band:
            continue
        box = [band[0], top + band[1], band[2], top + band[3]]
        if boxes and box[1] - boxes[-1][3] <= 10:
            last = boxes[-1]
            boxes[-1] = [min(last[0], box[0]), last[1], max(last[2], box[2]), box[3]]
        else:
            boxes.append(box)
    faded = Image.blend(pads[1], Image.new("RGB", size, "white"), 0.6)
    faded.paste(Image.new("RGB", size, (220, 30, 30)), mask=mask)
    out = io.BytesIO()
    faded.save(out, "PNG", optimize=True)
    return share, boxes[:20], out.getvalue()


def audit(ctx: JobContext) -> dict:
    data = ctx.input
    first = tuple(data.viewports[0]) if data.viewports else (1280, 800)
    skipped = []
    with BrowserSession(ctx, data.base_url, first, init_script=VITALS_INIT, bypass_csp=True) as s:
        auditor = Auditor(ctx, s)
        if data.role:
            account = ctx.account(data.role)
            if account is None:
                raise EnvironmentFailure(f"No test account is stored for the role {data.role}")
            login(s, account)
        for i, viewport in enumerate(data.viewports or [first]):
            s.viewport = tuple(viewport)
            s.page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
            for url in data.urls:
                ctx.check_cancelled()
                try:
                    auditor.page(absolute(data.base_url, url), i == 0)
                except (EnvironmentFailure, PolicyBlocked) as e:
                    skipped.append({"url": url, "reason": str(e)})
                except PlaywrightError as e:
                    if is_crash(e):
                        raise
                    skipped.append({"url": url, "reason": str(e).splitlines()[0][:300]})
    if data.urls and len(skipped) == len(data.urls) * len(data.viewports or [first]):
        raise EnvironmentFailure(f"No page could be audited: {skipped[0]['reason']}")
    return {"observations": [o.model_dump(mode="json") for o in auditor.found.values()], "metrics": auditor.metrics,
            "skipped": skipped}
