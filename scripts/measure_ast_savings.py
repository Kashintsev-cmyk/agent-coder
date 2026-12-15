"""Офлайн-сравнение. PYTHON_DOTENV_DISABLED=1 python -m scripts.measure_ast_savings"""

import ast
import asyncio
import json
import re
import statistics
import tempfile
from pathlib import Path
from time import perf_counter

from agent_coder.agent.compression import estimate_tokens
from agent_coder.agent.prefetch import build_prefetch_context
from agent_coder.agent.tool_results import fit_tool_result
from agent_coder.llm.types import ToolCall
from agent_coder.tools._python_ast import parse_python_symbols, resolve_symbol
from agent_coder.tools.read_file import _execute as read
from agent_coder.tools.registry import ToolContext
from agent_coder.tools.search import _execute as search

CASES = {
    "fix_boundary": "chunk",
    "fix_cancellation": "wait_and_close",
    "fix_regression": "normalize_name",
    "refactor_formatter": "format_admin",
    "refactor_validation": "parse_score",
    "refactor_typing": "combine",
    "agent/progress": "ProgressState.observe_read",
    "agent/prefetch": "build_prefetch_context",
    "tools/read_file": "_symbol_result",
    "tools/read_files": "_execute_result",
    "agent/tool_results": "append_tool_result",
    "agent/work_state": "make_read_digest",
    "agent/compression": "estimate_tokens",
    "tools/search": "_execute_result",
}


def source(case: str) -> bytes:
    if "/" in case:
        return Path(f"agent_coder/{case}.py").read_bytes()
    # Извлекаем исходник целевого файла без исполнения генератора.
    fixture = ast.parse(Path(f"benchmark/fixtures/{case}_fixture.py").read_text())
    for node in ast.walk(fixture):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "write_text"
        ):
            return str(ast.literal_eval(node.args[0])).encode()
    raise ValueError(case)


async def measure(root: Path) -> None:
    ctx = ToolContext(workspace=str(root))
    timings = []
    rows = []
    for case, query in CASES.items():
        data = source(case)
        (root / "sample.py").write_bytes(data)
        for _ in range(5):
            start = perf_counter()
            parsed = parse_python_symbols(data)
            timings.append((perf_counter() - start) * 1000)
        (symbol,) = resolve_symbol(parsed, query).candidates
        target = set(range(symbol.start_line, symbol.end_line + 1))
        path = {"path": "sample.py"}
        for mode in ("full", "window", "symbol", "outline", "prefetch"):
            start = perf_counter()
            outputs = []
            if mode == "window":
                hits = await search({**path, "query": f"def {symbol.name}("}, ctx)
                match = re.search(r":(\d+):", hits)
                if not match or int(match[1]) != symbol.definition_line:
                    raise ValueError((case, hits))
                outputs.append(hits)
                outputs.append(
                    await read(
                        {**path, "offset": max(0, int(match[1]) - 16), "limit": 120},
                        ctx,
                    )
                )
            elif mode == "prefetch":
                outputs.append(
                    await build_prefetch_context(f"sample.py {query}()", root)
                )
            elif mode == "symbol":
                outputs.append(await read({**path, "symbol": query}, ctx))
            elif mode == "outline":
                outputs.append(await read({**path, "outline": True}, ctx))
            else:
                outputs.append(await read(path, ctx))
            elapsed = (perf_counter() - start) * 1000
            call = ToolCall(id="bench", name="read_file", arguments=path)
            shown = (
                [fit_tool_result(call, out) for out in outputs]
                if mode != "prefetch"
                else outputs
            )
            text = "\n".join(shown)
            numbers = {int(i) for i in re.findall(r"^ *(\d+)│", text, re.M)}
            rows.append(
                {
                    "case": case,
                    "mode": mode,
                    "chars": len(text),
                    "bytes": len(text.encode()),
                    "tokens": estimate_tokens(
                        [{"role": "tool", "content": out} for out in shown]
                    ),
                    "calls": 0 if mode == "prefetch" else len(outputs),
                    "truncated": outputs != shown,
                    "relevant": len(numbers & target),
                    "extra": len(numbers - target),
                    "missing": len(target - numbers),
                    "ms": round(elapsed, 3),
                }
            )
    print(
        json.dumps(
            {
                "parse_p50_ms": statistics.median(timings),
                "parse_p95_ms": statistics.quantiles(
                    timings, n=100, method="inclusive"
                )[94],
                "rows": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(measure(Path(directory)))
