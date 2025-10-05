#!/usr/bin/env python3
"""
main.py — A showcase-ready coding assistant (CLI + optional FastAPI API).

Features:
- OpenAI chat backend (env-driven)
- Optional streaming in CLI and API
- Extracts first fenced Python block and executes in a restricted sandbox
- Clean errors, good defaults, production-leaning structure — all in one file

Usage:
  # CLI chat (executes first python block in the answer)
  export OPENAI_API_KEY=sk-...           # required
  python main.py chat "Write a Python function to fibonacci(n) and print first 10"

  # CLI no-exec, with streaming
  python main.py chat "Refactor this code ..." --no-exec --stream

  # Serve API (FastAPI + uvicorn required)
  pip install fastapi uvicorn openai
  python main.py serve --host 0.0.0.0 --port 8000

API:
  GET  /health
  POST /v1/chat    (query: prompt, execute_code, stream)
"""

from __future__ import annotations

import argparse
import io
import os
import re
import sys
import tempfile
import textwrap
import traceback
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

# -----------------------------
# Config
# -----------------------------

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

MAX_TOKENS = int(os.getenv("MAX_TOKENS", "800"))
ENABLE_CODE_EXEC = os.getenv("ENABLE_CODE_EXEC", "true").lower() == "true"
EXEC_TIMEOUT_SECS = int(os.getenv("EXEC_TIMEOUT_SECS", "8"))  # reserved for future timeouts
MAX_CODE_CHARS = int(os.getenv("MAX_CODE_CHARS", "5000"))

IMPORT_DENYLIST = [
    # keep it conservative for a portfolio demo
    "os", "sys", "subprocess", "shutil", "socket", "requests", "urllib", "http",
    "ftplib", "ctypes", "multiprocessing", "threading", "resource", "psutil",
    "pathlib", "pathlib.Path.unlink", "signal", "selectors"
]

SYSTEM_PROMPT = (
    "You are a senior Python coding assistant. "
    "Use clear, concise explanations. Where helpful, include exactly one Python fenced code block. "
    "Prefer the standard library. Avoid network calls. "
)

# -----------------------------
# Utilities
# -----------------------------

FENCE_RE = re.compile(
    r"```(?P<lang>[a-zA-Z0-9_\-\.]*)\n(?P<code>.*?)(?:\n)```",
    re.DOTALL,
)


def extract_fenced_code(text: str, prefer_lang: Optional[str] = "python") -> List[Tuple[str, str]]:
    """Returns a list of (lang, code) fences in order. Preferred lang sorted first."""
    fences = [(m.group("lang").strip() or "", m.group("code")) for m in FENCE_RE.finditer(text or "")]
    if prefer_lang:
        fences.sort(key=lambda t: 0 if t[0].lower() in (prefer_lang, "py") else 1)
    return fences


# -----------------------------
# Security: naive import guard
# -----------------------------

import ast


class ImportGuard(ast.NodeVisitor):
    def __init__(self, denylist: List[str]) -> None:
        self.denylist = [d.strip() for d in denylist if d.strip()]
        self.violations: List[Tuple[str, int]] = []

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._check(alias.name, node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        self._check(mod, node.lineno)

    def _check(self, name: str, lineno: int) -> None:
        for bad in self.denylist:
            if bad and name.split(".")[0] == bad.split(".")[0]:
                self.violations.append((name, lineno))

    @staticmethod
    def scan(code: str) -> List[Tuple[str, int]]:
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return []
        guard = ImportGuard(IMPORT_DENYLIST)
        guard.visit(tree)
        return guard.violations


# -----------------------------
# Restricted executor (demo)
# -----------------------------

SANDBOX_PREAMBLE = """\
# Minimal safe builtins (no file/network/process access)
__builtins__ = {
    "abs": abs, "all": all, "any": any, "bool": bool, "bytes": bytes, "callable": callable,
    "chr": chr, "complex": complex, "dict": dict, "enumerate": enumerate, "filter": filter,
    "float": float, "format": format, "frozenset": frozenset, "hash": hash,
    "hex": hex, "int": int, "isinstance": isinstance, "issubclass": issubclass, "iter": iter,
    "len": len, "list": list, "map": map, "max": max, "min": min, "next": next,
    "object": object, "oct": oct, "ord": ord, "pow": pow, "print": print, "range": range,
    "repr": repr, "reversed": reversed, "round": round, "set": set, "slice": slice,
    "sorted": sorted, "str": str, "sum": sum, "tuple": tuple, "zip": zip
}
"""

def sanitize(code: str) -> Tuple[bool, str]:
    if len(code) > MAX_CODE_CHARS:
        return False, f"Code too long (> {MAX_CODE_CHARS} chars)."
    violations = ImportGuard.scan(code)
    if violations:
        details = ", ".join(f"{name}@{lineno}" for name, lineno in violations)
        return False, f"Import blocked: {details}"
    return True, ""


def run_python(code: str) -> Dict[str, Any]:
    """
    Executes Python code in a restricted environment (no network, limited builtins).
    This is for demo/portfolio purposes. Not a security boundary in hostile contexts.
    """
    ok, reason = sanitize(code)
    if not ok:
        return {"ok": False, "stdout": "", "stderr": reason, "artifacts": {}}

    f_stdout, f_stderr = io.StringIO(), io.StringIO()
    with tempfile.TemporaryDirectory(prefix="exec_") as tmp:
        cwd = os.getcwd()
        os.chdir(tmp)
        try:
            g: Dict[str, Any] = {}
            l: Dict[str, Any] = {}
            snippet = SANDBOX_PREAMBLE + "\n" + textwrap.dedent(code)
            with redirect_stdout(f_stdout), redirect_stderr(f_stderr):
                exec(snippet, g, l)
            return {"ok": True, "stdout": f_stdout.getvalue(), "stderr": f_stderr.getvalue(), "artifacts": {}}
        except Exception:
            tb = traceback.format_exc(limit=2)
            return {"ok": False, "stdout": f_stdout.getvalue(), "stderr": tb, "artifacts": {}}
        finally:
            os.chdir(cwd)


# -----------------------------
# LLM Client
# -----------------------------

@dataclass
class OpenAIClient:
    api_key: str
    model: str

    def _client(self):
        try:
            from openai import OpenAI  # openai>=1.0
        except Exception as e:  # pragma: no cover
            raise RuntimeError("Missing 'openai' package. Install with: pip install openai") from e
        return OpenAI(api_key=self.api_key)

    def build_messages(self, user_prompt: str, history: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
        msgs: List[Dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        if history:
            msgs.extend(history[-8:])  # trim long convo
        msgs.append({"role": "user", "content": user_prompt})
        return msgs

    def chat(self, messages: List[Dict[str, str]], stream: bool = False, **kwargs) -> Any:
        client = self._client()
        if stream:
            return client.chat.completions.create(
                model=self.model, messages=messages, max_tokens=MAX_TOKENS, stream=True, **kwargs
            )
        return client.chat.completions.create(
            model=self.model, messages=messages, max_tokens=MAX_TOKENS, stream=False, **kwargs
        )


def ensure_api_key() -> None:
    if not OPENAI_API_KEY:
        print("❗ OPENAI_API_KEY is not set. Export it first.", file=sys.stderr)
        sys.exit(1)


def llm_answer(prompt: str, stream: bool = False, history: Optional[List[Dict[str, str]]] = None) -> Tuple[str, Optional[Iterable[str]]]:
    ensure_api_key()
    llm = OpenAIClient(api_key=OPENAI_API_KEY, model=OPENAI_MODEL)
    messages = llm.build_messages(prompt, history)
    if stream:
        # Return generator of text deltas
        completion = llm.chat(messages, stream=True)
        def gen() -> Iterable[str]:
            for chunk in completion:
                delta = getattr(chunk.choices[0].delta, "content", None)  # type: ignore[attr-defined]
                if delta:
                    yield delta
        return "", gen()
    else:
        completion = llm.chat(messages, stream=False)
        content = completion.choices[0].message.content  # type: ignore[attr-defined]
        return content or "", None


# -----------------------------
# CLI logic
# -----------------------------

def cli_chat(prompt: str, stream: bool, execute_code: bool) -> int:
    if stream:
        _, gen = llm_answer(prompt, stream=True)
        assert gen is not None
        print("— stream start —")
        buffer = []
        for token in gen:
            print(token, end="", flush=True)
            buffer.append(token)
        print("\n— stream end —")
        content = "".join(buffer)
    else:
        content, _ = llm_answer(prompt, stream=False)
        print(content)

    if execute_code and ENABLE_CODE_EXEC:
        fences = extract_fenced_code(content, prefer_lang="python")
        py_blocks = [(lang, code) for (lang, code) in fences if lang.lower() in ("", "py", "python")]
        if py_blocks:
            first_code = py_blocks[0][1]
            print("\n[ executor ] Running first Python block ...")
            result = run_python(first_code)
            if result["ok"]:
                if result["stdout"]:
                    print("[ stdout ]")
                    print(result["stdout"].rstrip())
                if result["stderr"]:
                    print("[ stderr ]")
                    print(result["stderr"].rstrip())
            else:
                print("[ exec error ]")
                print(result["stderr"].rstrip())
    return 0


# -----------------------------
# Optional FastAPI app
# -----------------------------

def build_app():
    try:
        from fastapi import FastAPI, HTTPException, Query
        from fastapi.responses import StreamingResponse, JSONResponse
    except Exception as e:
        raise RuntimeError("FastAPI not installed. Run: pip install fastapi uvicorn") from e

    app = FastAPI(
        title="Coding Assistant API",
        version="1.0.0",
        description="Single-file coding assistant with optional code execution."
    )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/v1/chat")
    def chat(
        prompt: str,
        execute_code: bool = Query(default=True, description="Execute first Python code block if present"),
        stream: bool = Query(default=False, description="Stream tokens via SSE"),
    ):
        ensure_api_key()

        if stream:
            def token_gen():
                try:
                    _, gen = llm_answer(prompt, stream=True)
                    for token in gen or []:
                        yield f"data: {token}\n\n"
                    yield "data: [DONE]\n\n"
                except Exception as e:
                    yield f"data: [ERROR] {e}\n\n"
            return StreamingResponse(token_gen(), media_type="text/event-stream")

        try:
            content, _ = llm_answer(prompt, stream=False)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"LLM call failed: {e}")

        exec_result: Optional[Dict[str, Any]] = None
        if execute_code and ENABLE_CODE_EXEC:
            fences = extract_fenced_code(content, prefer_lang="python")
            py_blocks = [(lang, code) for (lang, code) in fences if lang.lower() in ("", "py", "python")]
            if py_blocks:
                exec_result = run_python(py_blocks[0][1])

        return JSONResponse({
            "assistant_message": content,
            "executed": bool(exec_result),
            "execution": exec_result,
        })

    return app


def run_server(host: str, port: int):
    app = build_app()
    try:
        import uvicorn
    except Exception as e:
        raise RuntimeError("uvicorn not installed. Run: pip install uvicorn") from e
    uvicorn.run(app, host=host, port=port, reload=False, log_level="info")


# -----------------------------
# Entrypoint
# -----------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Coding Assistant (CLI + optional API)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chat = sub.add_parser("chat", help="Chat from CLI")
    p_chat.add_argument("prompt", type=str, help="Your prompt in quotes")
    p_chat.add_argument("--stream", action="store_true", help="Enable token streaming")
    p_chat.add_argument("--no-exec", action="store_true", help="Disable code execution")

    p_srv = sub.add_parser("serve", help="Run FastAPI server (requires fastapi+uvicorn)")
    p_srv.add_argument("--host", type=str, default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)

    if args.cmd == "chat":
        return cli_chat(args.prompt, stream=args.stream, execute_code=not args.no_exec)
    elif args.cmd == "serve":
        run_server(args.host, args.port)
        return 0
    else:
        parser.print_help()
        return 2


if __name__ == "__main__":
    sys.exit(main())
