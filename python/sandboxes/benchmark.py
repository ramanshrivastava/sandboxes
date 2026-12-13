"""Orchestrator: runs each provider hello-world N times, merges into results.json.

Usage:
    uv run python -m sandboxes.benchmark --iterations 10
    uv run python -m sandboxes.benchmark --iterations 10 --provider e2b,modal

Design notes (staff-engineer quality):
- MERGES into results.json, never overwrites. Providers not specified on --provider
  keep their previous results. Earlier version clobbered uninvolved providers
  (lost our E2B data when running `--provider modal`).
- Each provider is a thin subprocess wrapper. This is intentional — per-provider
  SDK versions don't need to live in one shared venv, and a stuck SDK can't
  corrupt a different provider's run.
- Skip semantics: if a provider's script prints `status: skipped`, the iteration
  is recorded as "skipped" and does NOT count against the success stats. This
  keeps skipped providers visible in the matrix without poisoning medians.
- Every run stamps the providers with an ISO timestamp + git SHA so we can
  cross-reference results.json entries against commits in the blog post.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
RESULTS_PATH = ROOT / "results.json"
ENV_FILE = ROOT / ".env"


def load_dotenv_into(env: dict[str, str]) -> dict[str, str]:
    """Parse .env file (if present) and return a merged env dict.

    Simple KEY=VALUE parser — handles quoted values, ignores comments and blanks.
    Explicitly does not invoke python-dotenv so the orchestrator has no required
    runtime dep on anything in python/pyproject.toml (benchmark.py runs from the
    same venv anyway, but the loader is tiny and explicit).
    """
    if not ENV_FILE.exists():
        return env
    for line in ENV_FILE.read_text().splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        k = k.strip()
        v = v.strip().strip("'").strip('"')
        if k and v and k not in env:
            env[k] = v
    return env


class Provider:
    """Describes how to invoke one provider's hello-world + how to time it."""

    def __init__(
        self,
        name: str,
        cmd: list[str],
        cwd: Path,
        note: str = "",
        env_unset: tuple[str, ...] = (),
    ) -> None:
        self.name = name
        self.cmd = cmd
        self.cwd = cwd
        self.note = note
        # Names of env vars to REMOVE before invoking this provider's subprocess.
        # Example: anthropic_sdk needs ANTHROPIC_API_KEY unset so claude-agent-sdk
        # falls through to the local Claude Code subscription auth path.
        self.env_unset = env_unset

    def __repr__(self) -> str:
        return f"Provider({self.name!r})"


def _py(module: str, note: str = "", env_unset: tuple[str, ...] = ()) -> Provider:
    return Provider(
        name=module.split(".")[-1].replace("_hello", "").replace("_code_exec", "_managed").replace("_sdk_hello", "_sdk"),
        cmd=["uv", "run", "python", "-m", module],
        cwd=HERE.parent,
        note=note,
        env_unset=env_unset,
    )


def _ts(ts_file: str, note: str = "", env_unset: tuple[str, ...] = ()) -> Provider:
    return Provider(
        name=ts_file.split("/")[-1].replace("_hello.ts", "").replace(".ts", ""),
        cmd=["npx", "--yes", "tsx", str(ROOT / "typescript" / ts_file)],
        cwd=ROOT / "typescript",
        note=note,
        env_unset=env_unset,
    )


# Declarative registry. Order is stable — the post cites providers in this order.
PROVIDERS: list[Provider] = [
    _py("sandboxes.e2b_hello", "E2B Firecracker microVM, `pip install e2b`"),
    _py("sandboxes.bead_hello", "bead Linux sandbox, `pip install e2b`"),
    _py("sandboxes.daytona_hello", "Daytona Cloud, `pip install daytona`"),
    _py("sandboxes.modal_hello", "Modal gVisor sandbox, `pip install modal`"),
    _py("sandboxes.runloop_hello", "Runloop devbox, `pip install runloop-api-client`"),
    _py("sandboxes.morph_hello", "Morph Cloud microVM, `pip install morphcloud`"),
    _py("sandboxes.anthropic_code_exec", "Anthropic managed code_execution tool (server-side)"),
    _py(
        "sandboxes.anthropic_sdk_hello",
        "Anthropic Claude Agent SDK via local subscription (tier 2 sandbox-runtime)",
        # claude-agent-sdk picks up ANTHROPIC_API_KEY and tries the API before
        # falling back to local Claude Code subscription. Strip the var so the
        # CLI auth path is used (which is what we actually want to measure).
        env_unset=("ANTHROPIC_API_KEY",),
    ),
    _py("sandboxes.cloudflare_hello", "Cloudflare Sandbox via bridge Worker HTTP API"),
    _py("sandboxes.sprite_hello", "Fly Sprites via local `sprite` CLI (tier 5, checkpoint-capable)"),
    _ts("sandboxes/vercel_hello.ts", "Vercel Sandbox Firecracker microVM, `@vercel/sandbox`"),
    _ts("sandboxes/blaxel_hello.ts", "Blaxel container, `@blaxel/core`"),
    _ts("sandboxes/just_bash_hello.ts", "just-bash in-process simulator (tier 1 reference)"),
]

_BY_NAME = {p.name: p for p in PROVIDERS}


def run_once(provider: Provider, timeout_s: int = 180) -> dict:
    """Invoke the provider's script once. Parse the last JSON line as the result."""
    # Merge current env with .env. Current env wins, so if you export a key
    # outside .env it still takes precedence.
    env = load_dotenv_into(dict(os.environ))
    # Remove per-provider-specified env vars (e.g. anthropic_sdk needs
    # ANTHROPIC_API_KEY unset to hit the subscription path, not the API).
    for var in provider.env_unset:
        env.pop(var, None)
    t0 = time.perf_counter()
    try:
        r = subprocess.run(
            provider.cmd,
            cwd=provider.cwd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"provider": provider.name, "status": "timeout", "timeout_s": timeout_s}
    wall_ms = (time.perf_counter() - t0) * 1000.0

    # Scan stdout for the last JSON-looking line. Scripts may print warnings first.
    last_line = ""
    for line in (r.stdout or "").splitlines():
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            last_line = s
    if not last_line:
        return {
            "provider": provider.name,
            "status": "no-output",
            "returncode": r.returncode,
            "stderr_tail": (r.stderr or "")[-400:],
            "stdout_tail": (r.stdout or "")[-400:],
            "wall_ms": wall_ms,
        }
    try:
        rec = json.loads(last_line)
    except json.JSONDecodeError:
        return {"provider": provider.name, "status": "bad-json", "raw": last_line[:400]}
    rec["wall_ms"] = wall_ms  # keep the outer wall-clock as a sanity-check
    return rec


def _median_pct(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    return sorted(values)[max(0, int(len(values) * pct) - 1)]


def summarize(runs: list[dict]) -> dict:
    """Derive cold/total medians over OK runs only (skipped/error excluded).

    Some providers use alternate field names:
      - anthropic_sdk:     to_first_tool_use_ms (model) + to_first_tool_result_ms (model+sandbox)
      - all others:        cold_ms (create) + total_ms (create + first byte)
    We surface both under summary when available so the post can cite the
    right flavor per provider.
    """
    ok = [r for r in runs if r.get("status") == "ok"]
    statuses = [r.get("status", "unknown") for r in runs]
    out: dict = {
        "n_total": len(runs),
        "n_ok": len(ok),
        "n_skipped": sum(1 for s in statuses if s and "skip" in s),
        "n_error": sum(1 for s in statuses if s in ("error", "timeout", "no-output", "bad-json")),
    }
    if not ok:
        return out

    cold = [r["cold_ms"] for r in ok if "cold_ms" in r]
    total = [r["total_ms"] for r in ok if "total_ms" in r]
    model = [r["to_first_tool_use_ms"] for r in ok if "to_first_tool_use_ms" in r]
    model_plus_sandbox = [
        r["to_first_tool_result_ms"] for r in ok if "to_first_tool_result_ms" in r
    ]

    if cold:
        out["cold_median_ms"] = statistics.median(cold)
        out["cold_p95_ms"] = _median_pct(cold, 0.95)
        out["cold_min_ms"] = min(cold)
        out["cold_max_ms"] = max(cold)
    if total:
        out["total_median_ms"] = statistics.median(total)
    if model:
        out["model_rtt_median_ms"] = statistics.median(model)
    if model_plus_sandbox and model:
        # sandbox-only = (model+sandbox) - model, paired by index
        pairs = list(zip(model, model_plus_sandbox))
        deltas = [mps - m for m, mps in pairs if m and mps]
        if deltas:
            out["sandbox_only_median_ms"] = statistics.median(deltas)
    return out


def git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True
        ).strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def load_existing() -> dict:
    if RESULTS_PATH.exists():
        try:
            return json.loads(RESULTS_PATH.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", "-n", type=int, default=10)
    parser.add_argument(
        "--provider",
        "-p",
        default=",".join(p.name for p in PROVIDERS),
        help="Comma-separated provider list.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print the provider registry and exit.",
    )
    args = parser.parse_args()

    if args.list:
        for p in PROVIDERS:
            print(f"  {p.name:20s}  {p.note}")
        return

    providers = [p.strip() for p in args.provider.split(",") if p.strip()]
    bad = [p for p in providers if p not in _BY_NAME]
    if bad:
        print(f"Unknown providers: {bad}. Known: {sorted(_BY_NAME)}", file=sys.stderr)
        sys.exit(2)

    results = load_existing()
    sha = git_sha()
    started_at = datetime.now(timezone.utc).isoformat()

    for name in providers:
        provider = _BY_NAME[name]
        print(
            f"\n=== {name} ({args.iterations} iterations) ===  # {provider.note}",
            file=sys.stderr,
        )
        runs: list[dict] = []
        for i in range(args.iterations):
            rec = run_once(provider)
            status = rec.get("status", "?")
            cold = rec.get("cold_ms")
            total = rec.get("total_ms")
            brief = f"cold={cold:.0f}ms total={total:.0f}ms" if cold and total else ""
            print(f"  [{i + 1}/{args.iterations}] {status:12s} {brief}", file=sys.stderr)
            runs.append(rec)
        # Discard the first run as fleet-cold warmup. Summarize the rest.
        warm = runs[1:] if len(runs) > 1 else runs
        results[name] = {
            "note": provider.note,
            "started_at": started_at,
            "git_sha": sha,
            "first_run_ms": runs[0].get("cold_ms") or runs[0].get("total_ms"),
            "raw_runs": runs,
            "summary": summarize(warm),
        }
        # Persist after each provider so a crash doesn't lose earlier work.
        RESULTS_PATH.write_text(json.dumps(results, indent=2, default=str))

    print(f"\nWrote {RESULTS_PATH}", file=sys.stderr)


if __name__ == "__main__":
    main()
