"""Rules, lock files and the vulnerability lookup. Nothing in the fixture repositories is executed."""

import json
import textwrap

import httpx
import pytest
from omniqa_contracts.enums import Severity
from omniqa_worker.repo.index import Repo, SourceFile, load
from omniqa_worker.scan import lockfiles, osv, rules
from omniqa_worker.scan.handler import _package, observations
from omniqa_worker.scan.lockfiles import Package


def python(tmp_path, code: str) -> set[str]:
    (tmp_path / "app.py").write_text(textwrap.dedent(code))
    return {i.rule for i in rules.run(load(tmp_path, lambda: None), lambda: None)}


@pytest.mark.parametrize(("code", "rule"), [
    ("def f():\n    name = request.args.get('f')\n    return open('/srv/' + name)", "user-path"),
    ("@app.get('/x')\ndef f(url: str):\n    return httpx.get(url)", "user-url"),
    ("def f():\n    return redirect(request.GET['next'])", "open-redirect"),
    ("def f():\n    return render_template_string(request.form['t'])", "template-injection"),
    ("def reset():\n    token = str(random.randint(0, 9999))", "insecure-token"),
    ("def make_token():\n    return random.choice(x)", "insecure-token"),
    ("c = AES.new(k, AES.MODE_ECB)", "weak-cipher"),
    ("jwt.decode(t, k, algorithms=['HS256', 'none'])", "jwt-none"),
    ("def f(r):\n    r.set_cookie('session', v)", "cookie-flags"),
    ("@csrf_exempt\ndef f(r): pass", "csrf-disabled"),
    ("def f(p):\n    tarfile.open(p).extractall('/x')", "archive-extraction"),
    ("etree.XMLParser(resolve_entities=True)", "xml-entities"), ("tempfile.mktemp()", "insecure-temp-file")])
def test_python_rules_match(tmp_path, code, rule):
    assert rule in python(tmp_path, code)


@pytest.mark.parametrize("code", [
    "def f():\n    name = secure_filename(request.args['f'])\n    return open('/srv/' + name)",
    "def f():\n    n = int(request.args['n'])\n    return open(f'/srv/{n}.txt')",
    "@app.get('/x')\ndef f(item: str):\n    return httpx.get(f'https://api.example.com/{item}')",
    "@app.get('/x')\ndef f(n: int):\n    return open(str(n))",
    "def f():\n    u = request.GET['next']\n    if url_has_allowed_host_and_scheme(u): return redirect(u)",
    "def f(r):\n    r.set_cookie('session', v, httponly=True)",
    "def f():\n    token = secrets.token_hex()\n    colour = random.choice(colours)",
    "def f(p):\n    tarfile.open(p).extractall('/x', filter='data')",
    "def f():\n    name = request.args['f']\n    name = 'fixed.txt'\n    return open(name)"])
def test_python_rules_leave_safe_code_alone(tmp_path, code):
    assert python(tmp_path, code) == set()


def test_tests_and_broken_files_are_skipped(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_x.py").write_text("tempfile.mktemp()")
    (tmp_path / "bad.py").write_text("def (")
    repo = load(tmp_path, lambda: None)
    assert rules.run(repo, lambda: None) == [] and any("bad.py" in n for n in repo.notes())


def test_a_static_match_keeps_its_key_when_lines_move_and_never_claims_proof():
    def keys(text):
        f = SourceFile("app.py", "python", text.encode(), text)
        return observations(rules.run(Repo(None, {"app.py": f}), lambda: None))

    a, b = keys("x = tempfile.mktemp()\n"), keys("import os\n\n\nx = tempfile.mktemp()\n")
    assert a[0].key == b[0].key and a[0].data["source"][0]["line_start"] == 1 and b[0].data["source"][0]["line_start"] == 4
    assert "has not been tested" in a[0].detail and a[0].evidence_level == "correlated"


# ---------------------------------------------------------------- lock files
LOCKS = {
    "web/package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {
        "": {"name": "shop"}, "node_modules/lodash": {"version": "4.17.15", "resolved": "https://registry.npmjs.org/l.tgz"},
        "node_modules/a/node_modules/@acme/ui": {"version": "1.0.0", "resolved": "https://npm.acme.internal/ui.tgz"},
        "node_modules/jest": {"version": "29.0.0", "dev": True}, "node_modules/local": {"link": True}}}),
    "yarn/yarn.lock": '# yarn lockfile v1\n\n"@babel/core@^7.0.0", "@babel/core@^7.1.0":\n  version "7.1.2"\n'
                      '  resolved "https://registry.yarnpkg.com/x"\n\nminimist@^1.2.0:\n  version "1.2.0"\n',
    "berry/yarn.lock": '"left-pad@npm:^1.3.0":\n  version: 1.3.0\n  resolution: "left-pad@npm:1.3.0"\n\n'
                       '"shop@workspace:.":\n  version: 0.0.0-use.local\n',
    "pnpm/pnpm-lock.yaml": "lockfileVersion: '9.0'\npackages:\n\n  '@types/node@20.1.0':\n    resolution: {integrity: x}\n\n"
                           "  express@4.17.1(supports-color@5):\n    resolution: {integrity: y}\n\nsnapshots:\n\n  zzz@1.0.0:\n    a: b\n",
    "py/uv.lock": '[[package]]\nname = "Flask_Login"\nversion = "0.5.0"\nsource = { registry = "https://pypi.org/simple" }\n'
                  '[[package]]\nname = "own"\nversion = "1.0"\nsource = { editable = "." }\n'
                  '[[package]]\nname = "inner"\nversion = "1.0"\nsource = { registry = "https://pypi.acme.com/simple" }\n',
    "rs/Cargo.lock": '[[package]]\nname = "own"\nversion = "0.1.0"\n[[package]]\nname = "time"\nversion = "0.1.42"\n'
                     'source = "registry+https://github.com/rust-lang/crates.io-index"\n',
    "go/go.mod": "module github.com/acme/x\nrequire (\n\tgithub.com/gin-gonic/gin v1.6.0\n\tgit.acme.com/x/y v1.0.0\n)\n",
    "requirements.txt": "django==3.2.1  # web\nrequests>=2\nuvicorn[standard]==0.11.0 ; python_version > '3'\n",
    "other/package.json": "{}", "Pipfile": "",
}


def test_lock_files_give_exact_public_versions(tmp_path):
    for path, text in LOCKS.items():
        p = tmp_path / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    packages, notes = lockfiles.read(tmp_path, lambda: None)
    assert {(p.ecosystem, p.name, p.version) for p in packages} == {
        ("npm", "lodash", "4.17.15"), ("npm", "jest", "29.0.0"), ("npm", "@babel/core", "7.1.2"), ("npm", "minimist", "1.2.0"),
        ("npm", "left-pad", "1.3.0"), ("npm", "@types/node", "20.1.0"), ("npm", "express", "4.17.1"),
        ("PyPI", "flask-login", "0.5.0"), ("crates.io", "time", "0.1.42"), ("Go", "github.com/gin-gonic/gin", "1.6.0"),
        ("PyPI", "django", "3.2.1"), ("PyPI", "uvicorn", "0.11.0")}
    assert next(p for p in packages if p.name == "jest").dev and notes == []


def test_a_private_index_keeps_all_names_at_home(tmp_path):
    (tmp_path / "requirements.txt").write_text("--extra-index-url https://pypi.acme.com/simple\nsecret-project==1.0\n")
    (tmp_path / "package.json").write_text("{}")
    packages, notes = lockfiles.read(tmp_path, lambda: None)
    assert packages == [] and "no lock file" in notes[0]


# ---------------------------------------------------------------- OSV
def service(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/querybatch":
        queries = json.loads(request.content)["queries"]
        assert all(set(q) <= {"package", "version", "page_token"} for q in queries)
        out = []
        for q in queries:
            hit = q["package"]["name"] == "lodash"
            if hit and "page_token" not in q:
                out.append({"vulns": [{"id": "GHSA-aaaa"}], "next_page_token": "t"})
            else:
                out.append({"vulns": [{"id": "CVE-2020-1"}, {"id": "GHSA-bbbb"}, {"id": "GHSA-gone"}]} if hit else {})
        return httpx.Response(200, json={"results": out})
    package = {"package": {"name": "lodash"}, "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": ""}]}]}
    id_ = request.url.path.rsplit("/", 1)[-1]
    fixed = {"GHSA-aaaa": "4.17.19", "GHSA-bbbb": "4.17.21"}.get(id_)
    if fixed:
        package["ranges"][0]["events"][1]["fixed"] = fixed
    return httpx.Response(200, json={
        "GHSA-aaaa": {"summary": "Prototype pollution", "aliases": ["CVE-2020-1"], "affected": [package],
                      "database_specific": {"severity": "HIGH"}},
        "GHSA-bbbb": {"summary": "Injection", "affected": [package], "database_specific": {"severity": "MODERATE"}},
        "CVE-2020-1": {"summary": "Same as the first"}, "GHSA-gone": {"withdrawn": "2021-01-01T00:00:00Z"}}[id_])


def test_lookup_joins_aliases_and_names_the_version_that_fixes_all():
    packages = [Package("npm", "lodash", "4.17.15", "package-lock.json"), Package("npm", "ok", "1.0.0", "package-lock.json")]
    with httpx.Client(transport=httpx.MockTransport(service)) as c:
        (v,), notes = osv.lookup(c, packages, lambda: None)
    assert v.ids == ["GHSA-aaaa", "GHSA-bbbb"] and v.severity == Severity.HIGH and v.fixed == "4.17.21" and notes == []
    o = _package(v)
    assert "2 known vulnerabilities" in o.title and "4.17.21" in o.data["fix"] and "did not check" in o.detail


def test_a_failing_service_is_an_error_not_a_clean_result():
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as c, pytest.raises(osv.LookupFailed):
        osv.lookup(c, [Package("npm", "x", "1", "p")], lambda: None)


@pytest.mark.parametrize(("vector", "score"), [
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", 9.8), ("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N", 6.1),
    ("CVSS:3.1/AV:L/AC:H/PR:L/UI:N/S:U/C:N/I:N/A:N", 0.0), ("CVSS:4.0/AV:N", None), ("nonsense", None)])
def test_cvss_scores(vector, score):
    assert osv.cvss3(vector) == score
