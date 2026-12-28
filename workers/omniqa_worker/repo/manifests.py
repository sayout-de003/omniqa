"""Dependencies, frameworks and environment variable names. Nothing is installed or resolved."""

import json
import re
import tomllib

from .index import Repo
from .languages import JS

_REQ = re.compile(r"^\s*([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*([^;#\s][^;#]*)?")

FRAMEWORKS = {  # (ecosystem, package) -> name
    ("pypi", "fastapi"): "FastAPI", ("pypi", "flask"): "Flask", ("pypi", "django"): "Django",
    ("pypi", "djangorestframework"): "Django REST framework", ("pypi", "sqlalchemy"): "SQLAlchemy",
    ("pypi", "sqlmodel"): "SQLModel", ("pypi", "starlette"): "Starlette", ("pypi", "celery"): "Celery",
    ("npm", "express"): "Express", ("npm", "next"): "Next.js", ("npm", "react"): "React", ("npm", "vue"): "Vue",
    ("npm", "react-router"): "React Router", ("npm", "react-router-dom"): "React Router",
    ("npm", "@nestjs/core"): "NestJS", ("npm", "svelte"): "Svelte", ("npm", "@angular/core"): "Angular",
    ("npm", "prisma"): "Prisma", ("npm", "@prisma/client"): "Prisma", ("npm", "mongoose"): "Mongoose",
    ("npm", "sequelize"): "Sequelize", ("npm", "fastify"): "Fastify", ("npm", "jest"): "Jest",
    ("npm", "vitest"): "Vitest", ("npm", "@playwright/test"): "Playwright", ("pypi", "pytest"): "pytest",
    ("composer", "laravel/framework"): "Laravel", ("composer", "symfony/framework-bundle"): "Symfony",
    ("composer", "doctrine/orm"): "Doctrine", ("composer", "phpunit/phpunit"): "PHPUnit", ("composer", "pestphp/pest"): "Pest",
    ("go", "github.com/gin-gonic/gin"): "Gin", ("go", "github.com/labstack/echo"): "Echo",
    ("go", "github.com/go-chi/chi"): "Chi", ("go", "gorm.io/gorm"): "GORM",
    ("cargo", "axum"): "Axum", ("cargo", "actix-web"): "Actix Web", ("cargo", "diesel"): "Diesel",
    ("cargo", "sea-orm"): "SeaORM", ("maven", "org.springframework.boot:spring-boot-starter-web"): "Spring MVC",
    ("maven", "org.springframework.boot:spring-boot-starter-webflux"): "Spring WebFlux",
    ("maven", "org.springframework:spring-webmvc"): "Spring MVC",
    ("maven", "org.springframework.boot:spring-boot-starter-data-jpa"): "JPA",
    ("maven", "org.springframework.boot:spring-boot-starter-security"): "Spring Security",
    ("maven", "org.junit.jupiter:junit-jupiter"): "JUnit", ("maven", "junit:junit"): "JUnit",
    ("maven", "org.springframework.boot:spring-boot-starter-test"): "JUnit",
    ("nuget", "microsoft.entityframeworkcore"): "Entity Framework Core", ("nuget", "xunit"): "xUnit",
    ("nuget", "nunit"): "NUnit",
}
_PY_IMPORTS = {"fastapi": "FastAPI", "flask": "Flask", "django": "Django", "rest_framework": "Django REST framework",
               "sqlalchemy": "SQLAlchemy", "sqlmodel": "SQLModel"}

_CONFIG = [
    re.compile(r"""os\.environ(?:\.get|\.setdefault)?\s*[\[(]\s*["'](\w+)["']"""),
    re.compile(r"""\bgetenv\s*\(\s*["'](\w+)["']"""),
    re.compile(r"""process\.env(?:\.(\w+)|\[\s*["'](\w+)["']\s*\])"""),
    re.compile(r"""import\.meta\.env\.(\w+)"""),
    re.compile(r"""\bos\.(?:Getenv|LookupEnv)\(\s*"(\w+)"""),
    re.compile(r"""\benv::var(?:_os)?\(\s*"(\w+)"""),
    re.compile(r"""GetEnvironmentVariable\(\s*"(\w+)"""),
    re.compile(r"""\benv\(\s*["'](\w+)["']"""),
]


def dependencies(repo: Repo) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []

    def add(name, version, ecosystem, manifest):
        out.append({"name": str(name), "version": str(version or "").strip(), "ecosystem": ecosystem, "manifest": manifest})

    def requirement(line, manifest):
        m = _REQ.match(line)
        if m and not line.lstrip().startswith(("-", "#")) and "://" not in line.split("#")[0].split("@")[0]:
            add(m[1], m[2], "pypi", manifest)

    for path, f in repo.files.items():
        name = path.rsplit("/", 1)[-1]
        try:
            if re.fullmatch(r"requirements[\w.-]*\.txt", name) or re.search(r"(^|/)requirements/[\w.-]+\.txt$", path):
                for line in f.text.splitlines():
                    requirement(line, path)
            elif name == "pyproject.toml":
                d = tomllib.loads(f.text)
                project = d.get("project", {})
                groups = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values(),
                          *d.get("dependency-groups", {}).values()]
                for group in groups:
                    for r in group:
                        if isinstance(r, str):
                            requirement(r, path)
                poetry = d.get("tool", {}).get("poetry", {})
                tables = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {}),
                          *(g.get("dependencies", {}) for g in poetry.get("group", {}).values())]
                for table in tables:
                    for k, v in table.items():
                        if k.lower() != "python":
                            add(k, v if isinstance(v, str) else v.get("version", "") if isinstance(v, dict) else "", "pypi", path)
            elif name == "Pipfile":
                d = tomllib.loads(f.text)
                for section in ("packages", "dev-packages"):
                    for k, v in d.get(section, {}).items():
                        add(k, v if isinstance(v, str) else "", "pypi", path)
            elif name in ("package.json", "composer.json"):
                d = json.loads(f.text)
                eco = "npm" if name == "package.json" else "composer"
                for section in ("dependencies", "devDependencies", "peerDependencies", "require", "require-dev"):
                    table = d.get(section)
                    for k, v in table.items() if isinstance(table, dict) else ():
                        add(k, v if isinstance(v, str) else "", eco, path)
            elif name == "go.mod":
                for m in re.finditer(r"^\s*(?:require\s+)?([\w.-]+\.[\w.-]+/\S+)\s+(v\S+)", f.text, re.M):
                    add(m[1], m[2], "go", path)
            elif name == "Cargo.toml":
                d = tomllib.loads(f.text)
                for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                    for k, v in d.get(section, {}).items():
                        add(k, v if isinstance(v, str) else v.get("version", ""), "cargo", path)
            elif name == "pom.xml":  # matched as text: XML entities in untrusted files are not worth the risk
                for m in re.finditer(r"<dependency>([\s\S]*?)</dependency>", f.text):
                    parts = dict(re.findall(r"<(groupId|artifactId|version)>\s*([^<\s]+)", m[1]))
                    if "artifactId" in parts:
                        add(f"{parts.get('groupId', '')}:{parts['artifactId']}", parts.get("version"), "maven", path)
            elif name.startswith("build.gradle"):
                for m in re.finditer(r"""(?:mplementation|api|compileOnly|runtimeOnly)\s*\(?\s*["']([\w.-]+:[\w.-]+)(?::([^"']+))?""", f.text):
                    add(m[1], m[2], "maven", path)
            elif name.endswith(".csproj"):
                for m in re.finditer(r'<PackageReference\s+Include="([^"]+)"(?:\s+Version="([^"]+)")?', f.text):
                    add(m[1], m[2], "nuget", path)
        except (ValueError, AttributeError, TypeError):
            repo.note(f"{path} is not valid and its dependencies were not read.")
    return out


def frameworks(repo: Repo, deps: list[dict[str, str]]) -> list[str]:
    # A Go module names its major version at the end: github.com/go-chi/chi/v5.
    found = {FRAMEWORKS[k] for d in deps if (k := (d["ecosystem"], re.sub(r"/v\d+$", "", d["name"].lower()))) in FRAMEWORKS}
    if any(p.endswith(".csproj") and "Microsoft.NET.Sdk.Web" in f.text for p, f in repo.files.items()):
        found.add("ASP.NET Core")
    for f in repo.of("python"):
        found |= {_PY_IMPORTS[h] for m in f.modules if (h := m.split(".")[0]) in _PY_IMPORTS}
    for f in repo.of(*JS):
        found |= {FRAMEWORKS[k] for m in f.modules if (k := ("npm", m)) in FRAMEWORKS}
    return sorted(found)


def config_keys(repo: Repo) -> list[str]:
    keys: set[str] = set()
    for path, f in repo.files.items():
        if path.rsplit("/", 1)[-1].startswith(".env"):
            keys |= set(re.findall(r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=", f.text, re.M))
        elif f.symbols or f.language in ("typescript", "javascript", "tsx", "python", "go", "rust", "php", "csharp", "java"):
            for rx in _CONFIG:
                for m in rx.finditer(f.text):
                    keys.add(next(g for g in m.groups() if g))
    return sorted(keys)
