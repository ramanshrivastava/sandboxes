"""Path B helper — validate that keys in .env actually authenticate before
burning benchmark iterations on a bad key.

Usage:
    uv run python -m sandboxes.check_keys
    # or
    uv run python -m sandboxes.check_keys --provider e2b,runloop

For each provider with credentials in .env, performs the lightest possible
authenticated API call. Does NOT create a sandbox — just confirms the key is
accepted. Any provider with a missing or rejected key is reported so the user
can fix it before running benchmark.py.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from sandboxes.common import load_env

RESULTS: list[dict] = []


def check(name: str, fn) -> None:
    try:
        fn()
        RESULTS.append({"provider": name, "status": "ok"})
        print(f"  [OK]      {name}")
    except ImportError as e:
        RESULTS.append({"provider": name, "status": "sdk-missing", "error": str(e)})
        print(f"  [SKIP]    {name} — SDK not installed: {e}")
    except Exception as e:  # noqa: BLE001
        RESULTS.append({"provider": name, "status": "auth-failed", "error": repr(e)})
        print(f"  [FAIL]    {name} — {type(e).__name__}: {str(e)[:120]}")


def check_e2b() -> None:
    if not os.environ.get("E2B_API_KEY"):
        raise RuntimeError("E2B_API_KEY not set")
    from e2b import Sandbox  # type: ignore[import-not-found]

    # Pull the first page of the SandboxPaginator. Auth-check without create.
    try:
        paginator = Sandbox.list()
        next(iter(paginator), None)
    except (TypeError, AttributeError):
        # Older SDK shape — fall back to creating/killing a tiny sandbox.
        sb = Sandbox.create(timeout=30)
        sb.kill()


def check_bead() -> None:
    key = os.environ.get("BEAD_API_KEY")
    if not key:
        raise RuntimeError("BEAD_API_KEY not set")
    if os.environ.get("E2B_SANDBOX_URL") is not None:
        raise RuntimeError("E2B_SANDBOX_URL must be unset when using bead")
    from e2b import Sandbox  # type: ignore[import-not-found]

    Sandbox.list(
        api_key=key,
        domain="bead.run",
        api_url="https://api.bead.run",
        debug=False,
    ).next_items()


def check_daytona() -> None:
    if not os.environ.get("DAYTONA_API_KEY"):
        raise RuntimeError("DAYTONA_API_KEY not set")
    from daytona import Daytona, DaytonaConfig  # type: ignore[import-not-found]

    client = Daytona(DaytonaConfig(api_key=os.environ["DAYTONA_API_KEY"]))
    # List should be auth-checked without creating anything.
    try:
        client.list()  # type: ignore[attr-defined]
    except AttributeError:
        # Shape may differ; creating + immediately deleting is the fallback.
        sb = client.create()
        client.delete(sb)


def check_modal() -> None:
    # Modal uses token file; fails on import if not set up.
    import modal  # type: ignore[import-not-found]

    app = modal.App.lookup("sandbox-blog-probe", create_if_missing=True)
    assert app is not None


def check_runloop() -> None:
    if not os.environ.get("RUNLOOP_API_KEY"):
        raise RuntimeError("RUNLOOP_API_KEY not set")
    import asyncio

    from runloop_api_client import AsyncRunloop  # type: ignore[import-not-found]

    async def _() -> None:
        client = AsyncRunloop()
        # Lightest read: list devboxes.
        await client.devboxes.list()

    asyncio.run(_())


def check_morph() -> None:
    if not os.environ.get("MORPH_API_KEY"):
        raise RuntimeError("MORPH_API_KEY not set")
    from morphcloud.api import MorphCloudClient  # type: ignore[import-not-found]

    client = MorphCloudClient()
    # List snapshots — auth check without compute.
    list(client.snapshots.list())


def check_anthropic() -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    from anthropic import Anthropic

    # Minimal non-tool call — confirms auth without triggering code_execution billing.
    client = Anthropic()
    client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=8,
        messages=[{"role": "user", "content": "ok"}],
    )


def check_vercel() -> None:
    if not os.environ.get("VERCEL_OIDC_TOKEN"):
        raise RuntimeError("VERCEL_OIDC_TOKEN not set (run `vercel env pull` in a linked project)")
    # @vercel/sandbox is a Node package — auth check deferred to the TS script.
    print("  [note]    Vercel auth is TS-side; token presence is the check.")


CHECKS = {
    "e2b": check_e2b,
    "bead": check_bead,
    "daytona": check_daytona,
    "modal": check_modal,
    "runloop": check_runloop,
    "morph": check_morph,
    "anthropic": check_anthropic,
    "vercel": check_vercel,
}


def main() -> None:
    load_env()
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--provider",
        "-p",
        default=",".join(CHECKS.keys()),
        help="Comma-separated providers.",
    )
    args = parser.parse_args()
    providers = [p.strip() for p in args.provider.split(",") if p.strip()]

    print("Checking credentials in .env...\n")
    for p in providers:
        if p not in CHECKS:
            print(f"  [?]       {p} — no check defined")
            continue
        check(p, CHECKS[p])

    ok = sum(1 for r in RESULTS if r["status"] == "ok")
    fail = sum(1 for r in RESULTS if r["status"] == "auth-failed")
    skip = sum(1 for r in RESULTS if r["status"] == "sdk-missing")
    print(f"\n{ok} ok · {fail} auth-failed · {skip} sdk-missing")
    sys.exit(0 if fail == 0 else 1)


if __name__ == "__main__":
    main()
