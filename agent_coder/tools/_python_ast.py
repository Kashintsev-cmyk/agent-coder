"""Индекс определений Python без доступа к файловой системе."""

import ast
import codecs
import io
import tokenize
from dataclasses import dataclass
from typing import Literal

MAX_AST_PARSE_BYTES = 2 * 1024 * 1024

Kind = Literal["class", "function", "async_function", "method", "async_method"]
Failure = Literal["syntax_error", "too_large", "decode_error", "recursion_error"]


@dataclass(frozen=True, slots=True)
class SymbolDef:
    name: str
    qualname: str
    kind: Kind
    start_line: int
    end_line: int
    header_end_line: int
    signature: str
    has_docstring: bool
    parent_qualname: str | None
    definition_line: int
    related: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class AstParseResult:
    lines: tuple[str, ...] = ()
    symbols: tuple[SymbolDef, ...] = ()
    error: Failure | None = None


@dataclass(frozen=True, slots=True)
class SymbolLookupResult:
    status: Literal["found", "ambiguous", "not_found"]
    candidates: tuple[SymbolDef, ...]
    outline: tuple[SymbolDef, ...] = ()


def _headers(source: str) -> tuple[dict[int, tuple[int, int]], dict[int, int]]:
    """Найти конец заголовка, пропуская двоеточия скобок и lambda."""
    headers = {}
    decorators: dict[int, int] = {}
    decorator = 0
    start = depth = pending_lambdas = 0
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.NAME and token.string in ("def", "class"):
            start = token.start[0]
            if decorator:
                decorators[start] = decorator
                decorator = 0
        elif (
            start
            and not depth
            and token.type == tokenize.NAME
            and token.string == "lambda"
        ):
            pending_lambdas += 1
        elif token.type == tokenize.OP:
            if (
                token.string == "@"
                and not depth
                and not token.line[: token.start[1]].strip()
                and not decorator
            ):
                decorator = token.start[0]
            if token.string in ("(", "[", "{"):
                depth += 1
            elif token.string in (")", "]", "}"):
                depth -= 1
            elif start and token.string == ":" and not depth:
                if pending_lambdas:
                    pending_lambdas -= 1
                    continue
                headers[start] = token.end
                start = 0
    return headers, decorators


def parse_python_symbols(source_bytes: bytes) -> AstParseResult:
    if len(source_bytes) > MAX_AST_PARSE_BYTES:
        return AstParseResult(error="too_large")
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(source_bytes).readline)
        # Кодек должен сохранять ASCII-разметку исходника и границы строк.
        if (
            codecs.lookup(encoding).name != "utf-8-sig"
            and b"def f():\n".decode(encoding) != "def f():\n"
        ):
            return AstParseResult(error="decode_error")
        source = source_bytes.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        if source.count("\n") != source_bytes.replace(b"\r\n", b"\n").replace(
            b"\r", b"\n"
        ).count(b"\n"):
            return AstParseResult(error="decode_error")
    except (
        LookupError,
        UnicodeError,
        SyntaxError,
        ValueError,
        TypeError,
        OverflowError,
    ):
        return AstParseResult(error="decode_error")
    try:
        tree = ast.parse(source)
        headers, decorators = _headers(source)
        lines = tuple(source.removesuffix("\n").split("\n")) if source else ()
        symbols: list[SymbolDef] = []

        # Подсказки только по локальным именам, без обхода зависимостей.
        definitions = {
            n.name: n.lineno
            for n in tree.body
            if isinstance(n, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        }
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name) and target.id.isupper():
                        definitions[target.id] = statement.lineno

        def related(
            node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
        ) -> tuple[tuple[str, int], ...]:
            refs: dict[str, int] = {}
            stack = list(ast.iter_child_nodes(node))
            while stack and len(refs) < 5:
                part = stack.pop()
                if isinstance(
                    part, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
                ):
                    continue
                if (
                    isinstance(part, ast.Name)
                    and isinstance(part.ctx, ast.Load)
                    and part.id in definitions
                    and definitions[part.id] != node.lineno
                ):
                    refs[part.id] = definitions[part.id]
                stack.extend(ast.iter_child_nodes(part))
            return tuple(sorted(refs.items()))

        def visit(node: ast.AST, parent: SymbolDef | None) -> None:
            if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                method = parent is not None and parent.kind == "class"
                kind: Kind
                if isinstance(node, ast.ClassDef):
                    kind = "class"
                elif isinstance(node, ast.AsyncFunctionDef):
                    kind = "async_method" if method else "async_function"
                else:
                    kind = "method" if method else "function"
                first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                if node.decorator_list:
                    first = min(first, decorators.get(node.lineno, first))
                end, col = headers[node.lineno]
                signature = "\n".join(
                    (*lines[node.lineno - 1 : end - 1], lines[end - 1][:col])
                ).strip()
                doc = ast.get_docstring(node, clean=False) is not None
                parent = SymbolDef(
                    node.name,
                    f"{parent.qualname}.{node.name}" if parent else node.name,
                    kind,
                    first,
                    node.end_lineno or end,
                    (node.body[0].end_lineno or end) if doc else end,
                    signature,
                    doc,
                    parent.qualname if parent else None,
                    node.lineno,
                    related(node),
                )
                symbols.append(parent)
            for child in ast.iter_child_nodes(node):
                visit(child, parent)

        visit(tree, None)
        return AstParseResult(lines, tuple(sorted(symbols, key=lambda s: s.start_line)))
    except RecursionError:
        return AstParseResult(error="recursion_error")
    except (SyntaxError, ValueError, tokenize.TokenError, KeyError, OverflowError):
        return AstParseResult(error="syntax_error")


def build_outline(result: AstParseResult, *, max_items: int = 80) -> list[SymbolDef]:
    return list(result.symbols[: max(0, max_items)])


def resolve_symbol(result: AstParseResult, query: str) -> SymbolLookupResult:
    matches = tuple(s for s in result.symbols if s.qualname == query) or tuple(
        s for s in result.symbols if s.name == query
    )
    if not matches:
        return SymbolLookupResult("not_found", (), tuple(build_outline(result)))
    return SymbolLookupResult("found" if len(matches) == 1 else "ambiguous", matches)


def build_class_context_header(
    result: AstParseResult, symbol: SymbolDef
) -> list[tuple[int, str]]:
    if symbol.kind not in ("method", "async_method"):
        return []
    for cls in result.symbols:
        if (
            cls.qualname == symbol.parent_qualname
            and cls.start_line < symbol.start_line <= cls.end_line
        ):
            end = min(
                cls.header_end_line, cls.definition_line + 5, symbol.start_line - 1
            )
            return [(i, result.lines[i - 1]) for i in range(cls.start_line, end + 1)]
    return []
