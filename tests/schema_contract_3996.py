"""Capture the real SDK's wire schema and documentation-free calling contract."""

import ast
import asyncio
import copy
import dataclasses
import hashlib
import inspect
import json
from pathlib import Path
from typing import Annotated, get_args, get_origin
from unittest.mock import Mock

from mcp.server.fastmcp import FastMCP
from pydantic.fields import FieldInfo

from stompy_ticketing.mcp_tools import register_ticketing_tools

ROOT = Path(__file__).resolve().parents[1]


def without_descriptions(value):
    if isinstance(value, list):
        return [without_descriptions(v) for v in value]
    if not isinstance(value, dict):
        return value
    # A parameter named "description" is data, not a JSON Schema keyword.
    return {
        k: ({name: without_descriptions(schema) for name, schema in v.items()}
            if k in {"properties", "patternProperties", "$defs", "definitions"}
            else without_descriptions(v))
        for k, v in value.items() if k != "description"
    }


def canonical(value):
    origin = get_origin(value)
    if origin is Annotated:
        base, *metadata = get_args(value)
        kept = []
        for note in metadata:
            if isinstance(note, str):
                continue
            if isinstance(note, FieldInfo):
                note = copy.copy(note)
                note.description = None
                if repr(note) == repr(FieldInfo()):
                    continue
            kept.append(canonical(note))
        return canonical(base) if not kept else {"type": canonical(base), "metadata": kept}
    if origin is not None:
        return {"origin": canonical(origin), "args": [canonical(v) for v in get_args(value)]}
    if inspect.isclass(value) or inspect.isfunction(value):
        return value.__module__ + "." + value.__qualname__
    if dataclasses.is_dataclass(value):
        return {"class": type(value).__name__, "fields": {
            f.name: canonical(getattr(value, f.name)) for f in dataclasses.fields(value)
        }}
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return repr(value)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def capture():
    mcp = FastMCP("3996-parameter-contract")
    db = Mock(side_effect=AssertionError("schema enumeration must not reach a database"))
    register_ticketing_tools(mcp, db, Mock(return_value=None), lambda p=None: p or "demo")
    tools = asyncio.run(mcp.list_tools())
    schemas, signatures, raw = {}, {}, {}
    for tool in tools:
        schemas[tool.name] = tool.model_dump(mode="json")
        function = mcp._tool_manager.get_tool(tool.name).fn
        signature = inspect.signature(function)
        raw[tool.name] = str(signature)
        signatures[tool.name] = {
            "parameters": [{"name": p.name, "kind": p.kind.name,
                            "default": canonical(p.default), "annotation": canonical(p.annotation)}
                           for p in signature.parameters.values()],
            "return": canonical(signature.return_annotation),
        }
    bodies = {}
    for path in sorted((ROOT / "stompy_ticketing").glob("*.py")):
        for function in ast.walk(ast.parse(path.read_text())):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool"
                for d in function.decorator_list
            ):
                bodies[function.name] = ast.dump(ast.Module(body=function.body, type_ignores=[]))
    db.assert_not_called()
    hashes = {name: {"schema": fingerprint(without_descriptions(schema)),
                     "signature": fingerprint(signatures[name]),
                     "implementation": fingerprint(bodies[name])}
              for name, schema in schemas.items()}
    return {"tools": schemas, "signatures": signatures, "raw_signatures": raw, "hashes": hashes}


if __name__ == "__main__":
    print(json.dumps(capture(), indent=2, sort_keys=True))
