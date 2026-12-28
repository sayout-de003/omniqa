"""Grammars and the node types that matter in each one."""

from dataclasses import dataclass, field
from functools import lru_cache
from importlib import import_module

from tree_sitter import Language, Parser

EXTENSIONS = {
    ".py": "python", ".pyi": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
    ".java": "java", ".go": "go", ".rs": "rust", ".php": "php", ".cs": "csharp",
}
# Counted in the language statistics, but only parsed by the text-based extractors.
OTHER = {
    ".rb": "ruby", ".kt": "kotlin", ".swift": "swift", ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp",
    ".scala": "scala", ".ex": "elixir", ".exs": "elixir", ".vue": "vue", ".svelte": "svelte", ".dart": "dart",
    ".html": "html", ".htm": "html", ".jinja": "html", ".jinja2": "html", ".j2": "html", ".css": "css",
    ".scss": "css", ".sql": "sql", ".prisma": "prisma", ".sh": "shell", ".yml": "yaml", ".yaml": "yaml",
    ".toml": "toml", ".json": "json", ".tf": "terraform", ".xml": "xml", ".gradle": "gradle", ".csproj": "xml",
    ".mod": "gomod", ".properties": "properties", ".txt": "text", ".md": "markdown", ".ini": "ini", ".cfg": "ini",
}
UNPARSED_CODE = {"ruby", "kotlin", "swift", "c", "cpp", "scala", "elixir", "vue", "svelte", "dart"}
JS = {"javascript", "typescript", "tsx"}

_MODULES = {
    "python": ("tree_sitter_python", "language"), "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"), "java": ("tree_sitter_java", "language"),
    "go": ("tree_sitter_go", "language"), "rust": ("tree_sitter_rust", "language"),
    "php": ("tree_sitter_php", "language_php"), "csharp": ("tree_sitter_c_sharp", "language"),
}


@lru_cache
def _language(name: str) -> Language:
    module, attr = _MODULES[name]
    return Language(getattr(import_module(module), attr)())


def parse(name: str, source: bytes):
    return Parser(_language(name)).parse(source)


@dataclass(frozen=True)
class Grammar:
    defs: dict[str, str]
    # call node type -> field that names the callee
    calls: dict[str, str]
    # nodes that name a scope without being a symbol: type -> field
    scopes: dict[str, str] = field(default_factory=dict)


_JS = Grammar(
    defs={"function_declaration": "function", "generator_function_declaration": "function",
          "class_declaration": "class", "abstract_class_declaration": "class", "method_definition": "method",
          "interface_declaration": "interface", "type_alias_declaration": "type", "enum_declaration": "enum"},
    calls={"call_expression": "function", "new_expression": "constructor"},
)
GRAMMARS: dict[str, Grammar] = {
    "python": Grammar({"function_definition": "function", "class_definition": "class"}, {"call": "function"}),
    "javascript": _JS, "typescript": _JS, "tsx": _JS,
    "java": Grammar(
        {"class_declaration": "class", "interface_declaration": "interface", "enum_declaration": "enum",
         "record_declaration": "class", "method_declaration": "method", "constructor_declaration": "constructor"},
        {"method_invocation": "name", "object_creation_expression": "type"}),
    "go": Grammar(
        {"function_declaration": "function", "method_declaration": "method", "type_spec": "type"},
        {"call_expression": "function"}),
    "rust": Grammar(
        {"function_item": "function", "struct_item": "struct", "enum_item": "enum", "trait_item": "trait"},
        {"call_expression": "function"}, {"impl_item": "type", "mod_item": "name"}),
    "php": Grammar(
        {"function_definition": "function", "class_declaration": "class", "interface_declaration": "interface",
         "trait_declaration": "trait", "method_declaration": "method"},
        {"function_call_expression": "function", "member_call_expression": "name", "scoped_call_expression": "name"}),
    "csharp": Grammar(
        {"class_declaration": "class", "interface_declaration": "interface", "struct_declaration": "struct",
         "record_declaration": "class", "enum_declaration": "enum", "method_declaration": "method",
         "constructor_declaration": "constructor"},
        {"invocation_expression": "function", "object_creation_expression": "type"}),
}
