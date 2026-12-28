"""JavaScript and TypeScript rules. They need the tree-sitter grammars of the worker extra."""

import pytest
from omniqa_worker.repo.index import load
from omniqa_worker.scan import rules


def found(tmp_path, code: str, name: str = "app.js") -> set[str]:
    (tmp_path / name).write_text(code)
    return {i.rule for i in rules.run(load(tmp_path, lambda: None), lambda: None)}


@pytest.mark.parametrize(("code", "rule"), [
    ("app.get('/f', (req, res) => { const { name } = req.query; res.sendFile('/srv/' + name) })", "user-path"),
    ("app.get('/p', async (req, res) => { const u = req.query.url; await fetch(u) })", "user-url"),
    ("app.get('/r', (req, res) => res.redirect(req.query.next))", "open-redirect"),
    ("const resetToken = Math.random().toString(36)", "insecure-token"),
    ("function makeToken() { return Math.random() }", "insecure-token"),
    ("crypto.createCipheriv('des-ede3', k, iv)", "weak-cipher"),
    ("jwt.verify(t, k, { algorithms: ['HS256', 'none'] })", "jwt-none"),
    ("res.cookie('session', id, { secure: true })", "cookie-flags"), ("res.cookie('sid', id)", "cookie-flags"),
    ("app.post('/u', (req, res) => User.create(req.body))", "mass-assignment"),
    ("import mongoose from 'mongoose'\nfunction f(req) { return User.findOne({ email: req.body.email }) }", "operator-injection"),
    ("localStorage.setItem('token', t)", "token-in-local-storage"), ("const f = new Function(body)", "dynamic-function")])
def test_rules_match(tmp_path, code, rule):
    assert rule in found(tmp_path, code)


@pytest.mark.parametrize("code", [
    "app.get('/f', (req, res) => { const id = parseInt(req.query.id); res.sendFile(`/srv/${id}.txt`) })",
    "app.get('/p', (req, res) => fetch(`https://api.example.com/${req.query.q}`))",
    "app.get('/r', (req, res) => { if (allowed.has(req.query.next)) res.redirect(req.query.next) })",
    "const colour = Math.random()", "res.cookie('session', id, { httpOnly: true })", "res.cookie('theme', 'dark')",
    "User.create({ name: req.body.name })", "localStorage.setItem('theme', 'dark')"])
def test_safe_code_is_left_alone(tmp_path, code):
    assert found(tmp_path, code) == set()


def test_typescript_is_read_too(tmp_path):
    assert "open-redirect" in found(tmp_path, "export const go = (req: Request, res: Response): void => res.redirect(req.query.to as string)",
                                    "go.ts")
