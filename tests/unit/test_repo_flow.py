"""Request input followed to dangerous calls. A result is a possible problem, never a confirmed one."""

import textwrap

import pytest

pytest.importorskip("tree_sitter_python")

from omniqa_worker.repo.analyze import analyze_tree  # noqa: E402


@pytest.fixture
def flows(tmp_path):
    def run(files: dict[str, str]) -> dict[tuple[str, str, int], object]:
        for path, text in files.items():
            p = tmp_path / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(text).lstrip("\n"))
        issues = analyze_tree(tmp_path).static_issues
        run.all = issues
        return {(i.rule, i.ref.path, i.ref.line_start): i for i in issues if i.rule.startswith("flow-")}
    return run


def test_fastapi_parameters_reach_sinks(flows):
    found = flows({"app.py": """
        import subprocess
        from uuid import UUID
        from fastapi import FastAPI, Depends
        from fastapi.responses import RedirectResponse, FileResponse
        from pydantic import BaseModel
        app = FastAPI()

        class Body(BaseModel):
            id: int
            name: str

        @app.get("/a")
        def a(q: str, n: int, ref: UUID, db=Depends(get_db)):
            sql = f"SELECT * FROM t WHERE name = '{q}'"
            db.execute(sql)
            db.execute(f"SELECT * FROM t WHERE id = {n} AND r = '{ref}'")
            db.execute("SELECT * FROM t WHERE name = ?", (q,))

        @app.post("/b")
        def b(body: Body, db=Depends(get_db)):
            db.execute(f"DELETE FROM t WHERE id = {body.id}")
            subprocess.run("ls " + body.name, shell=True)
            subprocess.run(["ls", body.name])

        @app.get("/c")
        def c(next: str, name: str):
            open("/data/" + name)
            if next == "x":
                return RedirectResponse(f"/items/{next}")
            return RedirectResponse(next)
        """})
    assert set(found) == {("flow-sql", "app.py", 15), ("flow-shell", "app.py", 22), ("flow-file", "app.py", 27), ("flow-redirect", "app.py", 30)}
    i = found["flow-sql", "app.py", 15]
    assert i.source.line_start == 13 and i.source.path == "app.py" and "parameter `q`" in i.detail
    assert i.confidence == "medium" and "not confirmed at run time" in i.detail and i.title.startswith("Request input may")


def test_flask_and_django_request_objects(flows):
    found = flows({
        "web.py": """
            import os
            from flask import Flask, request, redirect, abort
            from markupsafe import escape
            from werkzeug.utils import secure_filename
            app = Flask(__name__)

            @app.get("/x/<int:id>/<name>")
            def x(id, name):
                os.system("ping %s" % request.args["host"])
                os.system(f"ping {id}")
                page = request.args.get("page", type=int)
                cur.execute("select a from b limit " + str(page))
                open(os.path.join("/up", secure_filename(name)))
                open(os.path.join("/up", name))
                if request.args.get("go") not in ALLOWED:
                    abort(400)
                redirect(request.args.get("go"))
                return f"<h1>{name}</h1>" if name else f"<h1>{escape(name)}</h1>"
        """,
        "views.py": """
            from django.db import connection
            def search(request):
                term = request.GET.get("q", "")
                with connection.cursor() as c:
                    c.execute("SELECT id FROM t WHERE n = '%s'" % term)
        """,
    })
    assert set(found) == {("flow-shell", "web.py", 9), ("flow-file", "web.py", 14), ("flow-redirect", "web.py", 17), ("flow-html", "web.py", 18),
                          ("flow-sql", "views.py", 5)}
    assert found["flow-redirect", "web.py", 17].confidence == "low"
    assert "compared with something first" in found["flow-redirect", "web.py", 17].detail


def test_python_one_call_deep_and_no_further(flows):
    found = flows({
        "app.py": """
            from flask import Flask, request
            import store
            app = Flask(__name__)

            def term():
                return request.args["q"]

            @app.get("/s")
            def s():
                store.find(term())
                store.deep(request.args["q"])
                store.typed(request.args["q"])
        """,
        "store.py": """
            def find(name):
                db.execute(f"select * from t where n = '{name}'")
            def deep(name):
                deeper(name)
            def deeper(name):
                db.execute(f"select * from u where n = '{name}'")
            def typed(name: int):
                db.execute(f"select * from v where n = '{name}'")
        """,
    })
    assert set(found) == {("flow-sql", "store.py", 2)}
    i = found["flow-sql", "store.py", 2]
    assert i.source.path == "app.py" and "through store.find()" in i.detail
    # The pattern rule on the same line is replaced; the lines the flow does not reach keep theirs.
    assert {(x.rule, x.ref.line_start) for x in flows.all if x.rule == "sql-string-building"} == {("sql-string-building", 6), ("sql-string-building", 8)}


def test_express_and_browser_sinks(flows):
    found = flows({
        "server.js": """
            const express = require("express");
            const fs = require("fs");
            const { exec } = require("child_process");
            const path = require("path");
            const app = express();
            app.get("/a/:id", async (req, res) => {
              const { q, page = 1 } = req.query;
              await db.query(`SELECT * FROM t WHERE n = '${q}'`);
              await db.query("SELECT * FROM t WHERE n = $1", [q]);
              await db.query({ text: "SELECT 1 WHERE a = $1", values: [q] });
              await db.query("SELECT * FROM t LIMIT " + Number(page));
              exec("convert " + req.body.file);
              fs.readFileSync(path.join("/up", req.params.id));
              fs.readFileSync(path.join("/up", path.basename(req.params.id)));
              cache.get(req.params.id);
              res.send(`<p>${q}</p>`);
              res.send(`<p>${escapeHtml(q)}</p>`);
              if (req.query.a) return res.redirect(req.query.next);
              res.redirect("/items/" + q);
              res.json({ q });
            });
        """,
        "page.jsx": """
            export function Page() {
              const term = new URLSearchParams(window.location.search).get("q");
              document.getElementById("x").innerHTML = "<b>" + term + "</b>";
              return <div title={term} dangerouslySetInnerHTML={{ __html: DOMPurify.sanitize(term) }}>{term}</div>;
            }
        """,
    })
    assert set(found) == {("flow-sql", "server.js", 8), ("flow-shell", "server.js", 12), ("flow-file", "server.js", 13),
                          ("flow-html", "server.js", 16), ("flow-redirect", "server.js", 18), ("flow-html", "page.jsx", 3)}
    assert found["flow-sql", "server.js", 8].source.line_start == 7
    assert "inner-html" not in {i.rule for i in flows.all if i.ref.path == "page.jsx" and i.ref.line_start == 3}


def test_typescript_controllers_and_one_call_deep(flows):
    found = flows({
        "items.controller.ts": """
            import { runQuery } from "./store";
            @Controller("items")
            export class Items {
              @Get()
              list(@Query("sort") sort: string, @Query("n") n: number, @Param("id", ParseIntPipe) id: string) {
                if (!ALLOWED.includes(sort)) throw new BadRequestException();
                this.db.query(`SELECT * FROM t ORDER BY ${sort} LIMIT ${n} OFFSET ${id}`);
                this.db.query(`SELECT * FROM t LIMIT ${n} OFFSET ${id}`);
              }
            }
            export async function GET(request: Request) {
              return runQuery((await request.json()).name as string);
            }
        """,
        "store.ts": "export const runQuery = async (name: string) => {\n  return pool.query(`select a from b where c = '${name}'`);\n};\n",
    })
    assert set(found) == {("flow-sql", "items.controller.ts", 7), ("flow-sql", "store.ts", 2)}
    assert found["flow-sql", "items.controller.ts", 7].confidence == "low"
    assert found["flow-sql", "store.ts", 2].source.path == "items.controller.ts" and "through runQuery()" in found["flow-sql", "store.ts", 2].detail


def test_tests_and_unrelated_code_stay_quiet(flows):
    assert flows({
        "test_app.py": "def test_a(request):\n    os.system(request.args['x'])\n",
        "tool.py": "import os, sys\ndef run(name):\n    os.system(name)\n",
        "a.test.js": "it('x', (req) => { eval(req.query.a); });\n",
        "lib.js": "export function f(name) { return eval(name); }\nconst req = make();\nfetch(req.url);\n",
    }) == {}
