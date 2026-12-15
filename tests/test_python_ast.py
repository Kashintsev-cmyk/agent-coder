import pytest

from agent_coder.tools._python_ast import (
    MAX_AST_PARSE_BYTES,
    build_class_context_header,
    build_outline,
    parse_python_symbols,
    resolve_symbol,
)


def test_ranges_and_scopes():
    result = parse_python_symbols(b"""@first
@second(x=1)
class Box[T](Base):
    'doc'
    @classmethod
    async def get(
        cls, x: dict[str, int] = {}, # comment
    ) -> int:
        'doc'
        def inner(): ...
        return inner()
    class Nested:
        @staticmethod
        def run(): pass
def identity[T](x:T) -> T: return x
""")
    box, get, inner, _, run, identity = result.symbols
    assert (box.start_line, box.header_end_line, box.end_line) == (1, 4, 14)
    assert (get.kind, get.start_line, get.header_end_line, get.end_line) == (
        "async_method",
        5,
        9,
        11,
    )
    assert get.has_docstring and get.signature.endswith("-> int:")
    assert build_class_context_header(result, get)[-1] == (4, "    'doc'")
    assert (inner.kind, inner.qualname) == ("function", "Box.get.inner")
    assert run.qualname == "Box.Nested.run" and run.kind == "method"
    assert identity.signature == "def identity[T](x:T) -> T:"
    assert build_outline(result, max_items=1) == [box]


def test_duplicates():
    result = parse_python_symbols(b"""class A:
    @property
    def x(self): ...
    @x.setter
    def x(self,v): ...
class B:
    def x(self): pass
@overload
def f(): ...
@overload
def f(x): ...
async def run(): pass
""")
    assert len(resolve_symbol(result, "x").candidates) == 3
    assert resolve_symbol(result, "A.x").status == "ambiguous"
    assert resolve_symbol(result, "B.x").status == "found"
    assert resolve_symbol(result, "f").status == "ambiguous"
    assert resolve_symbol(result, "absent").outline == result.symbols
    assert result.symbols[-1].kind == "async_function"


@pytest.mark.parametrize("encoding", ["cp1251", "utf-8", "utf-8-sig"])
def test_encoding(encoding):
    result = parse_python_symbols(
        f"# coding: {encoding}\r\ndef имя():\r\n    'текст'\r\n".encode(encoding)
    )
    assert result.symbols[0].name == "имя"
    assert result.lines[-1] == "    'текст'"


@pytest.mark.parametrize(
    "data,reason",
    [
        (b"def (", "syntax_error"),
        (b"\x00", "syntax_error"),
        (b"\xff", "decode_error"),
        (b"# coding: missing", "decode_error"),
        (b"x" * (MAX_AST_PARSE_BYTES + 1), "too_large"),
        (b"x+" * 5000 + b"1", "recursion_error"),
        (b"", None),
        (b"# comment\nimport sys", None),
    ],
)
def test_bad_or_empty(data, reason):
    result = parse_python_symbols(data)
    assert result.error == reason and not result.symbols


def test_local_hints_are_bounded_and_do_not_expand_dependencies():
    parsed = parse_python_symbols(
        b"LIMIT=3\ndef helper(): return LIMIT\ndef work(): return helper()\n"
    )
    assert parsed.symbols[1].related == (("helper", 2),)
    assert parsed.symbols[0].related == (("LIMIT", 1),)


def test_parenthesized_decorator():
    result = parse_python_symbols(b"@(\n    decorate\n)\ndef f(): pass\n")
    assert result.symbols[0].start_line == 1


@pytest.mark.parametrize("annotation", ["lambda: 1", "lambda x=lambda: 1: x()"])
def test_lambda_return_annotation(annotation):
    signature = f"def f() -> {annotation}:"
    result = parse_python_symbols(f"{signature} pass\n".encode())
    assert build_outline(result)[0].signature == signature
