"""Page audits: accessibility, keyboard use, visual comparison, security headers, performance, layout and the
facts for the UX review."""

import hashlib
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.discovery import Observation
from omniqa_contracts.enums import EvidenceLevel, EvidenceType, Severity
from playwright.sync_api import Error as PlaywrightError

from ..common import absolute, route_of
from ..errors import DeadlineExceeded, EnvironmentFailure, PolicyBlocked
from ..runtime import JobContext
from .dom import LAYOUT, MOTION, VITALS, VITALS_INIT
from .images import CHANGED_SHARE, compare_images
from .keyboard import KeyboardAudit
from .login import dismiss_consent, login
from .session import BrowserSession, is_crash
from .ux import capture_page

IMPACT = {"critical": Severity.HIGH, "serious": Severity.MEDIUM, "moderate": Severity.LOW, "minor": Severity.INFO}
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
            if self.ctx.input.reduced_motion and first_viewport:
                self.reduced_motion(url, route)
        if "ux" in checks:  # last, because it uses the page
            capture_page(s, url, self.role, act=first_viewport)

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
        if m["overlaps"]:
            problems.append(("overlap", f"Text on {route} is drawn over other text at {view}",
                             "; ".join(f"{a} and {b}" for a, b in m["overlaps"]), Severity.MEDIUM, m["overlaps"]))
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
        page, schemes = self.s.page, self.ctx.input.color_schemes
        page.evaluate("() => { scrollTo(0, 0); return document.fonts.ready.then(() => true); }")
        light = self._whole()
        if light is None:
            return
        if "light" in schemes:
            self._views(url, route, light, "")
        if "dark" in schemes:
            try:
                page.emulate_media(color_scheme="dark")
                page.wait_for_timeout(400)
                if self._variant(url, route, light, "dark") and "accessibility" in self.ctx.input.checks:
                    self._dark_contrast(route)
            finally:
                page.emulate_media(color_scheme="light")

    def _whole(self) -> bytes | None:
        return self.s.capture(self.ctx.input.mask_selectors, full_page=True)

    def _variant(self, url: str, route: str, normal: bytes, name: str) -> bool:
        """Compares a variant of the page, if the page has one at all."""
        now = self._whole()
        differs = now is not None and compare_images(normal, now)[0] > CHANGED_SHARE
        self.metrics.setdefault(route, {})[f"has_{name.replace('-', '_')}_variant"] = differs
        if differs:
            self._views(url, route, now, f";{name}")
        return differs

    def _views(self, url: str, route: str, whole: bytes, variant: str) -> None:
        view = f"{self.s.viewport[0]}x{self.s.viewport[1]}{variant}"
        self._compare(url, route, view, whole)
        for css in self.ctx.input.components:
            part = f"{view};{component_key(css)}"
            try:
                found = self.s.page.locator(css).locator("visible=true")
                now = self.s.capture(self.ctx.input.mask_selectors, element=found.first) if found.count() else None
            except PlaywrightError as e:
                if is_crash(e):
                    raise
                self.metrics.setdefault("component_errors", {})[css] = str(e).splitlines()[0][:200]
                continue
            if now is not None:
                self._compare(url, route, part, now, css)
            elif baseline := self._baseline(url, part):
                self.note("visual_diff", f"visual_diff:{route}:{part}", f"The component {css} is missing on {route} at {view}",
                          "The approved baseline shows it, but it is not visible now.", Severity.MEDIUM, [baseline],
                          component=css, baseline_evidence_id=baseline)

    def _baseline(self, url: str, view: str) -> str | None:
        known = self.ctx.input.baselines
        return known.get(f"{url}|{view}") or known.get(f"{urlsplit(url).path}|{view}")

    def _compare(self, url: str, route: str, view: str, now: bytes, component: str | None = None) -> None:
        about = {"url": url, "viewport": view, "role": self.role} | ({"component": component} if component else {})
        what = f"{component} on {route}" if component else route
        current = self.ctx.upload(EvidenceType.SCREENSHOT, now, "image/png", f"{what} at {view}",
                                  extra={**about, "baseline_candidate": True})
        baseline = self._baseline(url, view)
        if baseline is None:
            return
        share, regions, picture = compare_images(self.ctx.download(baseline), now)
        self.metrics.setdefault(route, {})[f"visual_change_{view}"] = round(share, 5)
        if share <= CHANGED_SHARE:
            return
        diff = self.ctx.upload(EvidenceType.VISUAL_DIFF, picture, "image/png", f"Changes on {what} at {view}", extra=about)
        self.note("visual_diff", f"visual_diff:{route}:{view}", f"{what} looks different at {view}",
                  f"{share:.2%} of the {'component' if component else 'page'} differs from the approved baseline.",
                  Severity.MEDIUM if share > 0.05 else Severity.LOW, [diff, current, baseline],
                  changed_share=share, regions=regions, current_evidence_id=current, baseline_evidence_id=baseline,
                  **({"component": component} if component else {}))

    def _dark_contrast(self, route: str) -> None:
        self.s.page.add_script_tag(content=axe_source())
        found = self.s.page.evaluate("""() => axe.run(document, { resultTypes: ['violations'],
          runOnly: { type: 'rule', values: ['color-contrast'] } }).then(r => r.violations.flatMap(v => v.nodes.map(
          n => ({ html: n.html.slice(0, 300), why: n.failureSummary, target: String(n.target[0]) }))))""")
        if found:
            shot = self.s.screenshot(f"{route} in the dark theme")
            self.note("axe_violation", f"axe_violation:{route}:color-contrast:dark", f"Low contrast in the dark theme ({route})",
                      f"{len(found)} element(s), for example {found[0]['html']}. {found[0]['why']}", Severity.MEDIUM, [shot],
                      EvidenceLevel.DETERMINISTIC, rule="color-contrast", wcag=["wcag143"], theme="dark",
                      selectors=[n["target"] for n in found[:10]], count=len(found))

    def reduced_motion(self, url: str, route: str) -> None:
        page = self.s.page
        normal = self._whole()
        try:
            page.emulate_media(reduced_motion="reduce")
            self.s.goto(url)  # scripts read the preference when they start
            page.wait_for_timeout(500)
            moving = page.evaluate(MOTION)
            if moving:
                self.note("motion_not_reduced", f"motion_not_reduced:{route}",
                          f"{route} keeps moving when less motion is asked for",
                          f"Still animated with prefers-reduced-motion: {'; '.join(moving)}. Related: WCAG 2.2.2 Pause, "
                          "Stop, Hide (A) and 2.3.3 Animation from Interactions (AAA).", Severity.LOW,
                          wcag=["wcag222", "wcag233"], oracle="heuristic", elements=moving)
            if normal is not None:
                self._variant(url, route, normal, "reduced-motion")
        finally:
            page.emulate_media(reduced_motion="no-preference")

    # ---- keyboard
    def keyboard(self, url: str) -> None:
        route = route_of(url)
        about = self.metrics.setdefault(route, {})
        if "redirected_to" in about or "status" in about:
            return
        self.s.goto(url)
        dismiss_consent(self.s)
        self.s.goto(url)  # from the start of the page, without the consent banner
        given = self.ctx.input.dialog_openers
        about["keyboard"] = KeyboardAudit(self.s, self.note, route).run(given.get(url) or given.get(urlsplit(url).path) or [])


def component_key(css: str) -> str:
    return f"c-{hashlib.sha256(css.encode()).hexdigest()[:10]}"


def audit(ctx: JobContext) -> dict:
    data = ctx.input
    viewports = [tuple(v) for v in data.viewports] or [(1280, 800)]
    skipped: list[dict[str, str]] = []
    done = 0

    def each(work: Callable[[str], None]) -> None:
        nonlocal done
        for url in data.urls:
            ctx.check_cancelled()
            try:
                work(absolute(data.base_url, url))
                done += 1
            except (EnvironmentFailure, PolicyBlocked) as e:
                skipped.append({"url": url, "reason": str(e)})
            except PlaywrightError as e:
                if is_crash(e):
                    raise
                skipped.append({"url": url, "reason": str(e).splitlines()[0][:300]})

    with BrowserSession(ctx, data.base_url, viewports[0], init_script=VITALS_INIT, bypass_csp=True) as s:
        auditor = Auditor(ctx, s)
        if data.role:
            account = ctx.account(data.role)
            if account is None:
                raise EnvironmentFailure(f"No test account is stored for the role {data.role}")
            login(s, account)

        def resize(viewport: tuple[int, int]) -> None:
            s.viewport = viewport
            s.page.set_viewport_size({"width": viewport[0], "height": viewport[1]})

        complete = True
        try:
            for i, viewport in enumerate(viewports):
                resize(viewport)
                each(lambda url, first=i == 0: auditor.page(url, first))
            if "accessibility" in data.checks:  # last, because it is the slowest
                resize(viewports[0])
                each(auditor.keyboard)
        except DeadlineExceeded:
            if not done:
                raise
            complete = False  # what was found so far is still reported
    if data.urls and not done:
        raise EnvironmentFailure(f"No page could be audited: {skipped[0]['reason']}")
    return {"observations": [o.model_dump(mode="json") for o in auditor.found.values()], "metrics": auditor.metrics,
            "skipped": skipped, "complete": complete}
