import asyncio
import os
import sys
import time

import asyncpg

# How long ONE connect may take, and how long the whole wait may take.
CONNECT_TIMEOUT = float(os.getenv("WAIT_FOR_DB_CONNECT_TIMEOUT", "5"))
TOTAL_BUDGET = float(os.getenv("WAIT_FOR_DB_SECONDS", "180"))
RETRY_DELAY = float(os.getenv("WAIT_FOR_DB_RETRY_SECONDS", "2"))


async def _connect(dsn):
    """Connect with BOTH bounds, because they catch different failures.

    2026-11-29 12:57: the container was recreated while the warp tunnel was
    down, so this netns could not reach postgres. `asyncpg.connect(dsn)` has no
    timeout of its own for a socket that is accepted but never answers (or a
    route that swallows packets): the process sat here for good. main.py never
    started, so there was no `running commit`, no `[LoopHeartbeat]`, no
    `/health`, no SIGUSR1 handler, and the deploy proof said "INCOMPLETE" with
    no reason. A wait that cannot say anything is worse than a fast failure:
    `restart: always` would have retried it.
    """
    return await asyncio.wait_for(
        asyncpg.connect(dsn, timeout=CONNECT_TIMEOUT),
        timeout=CONNECT_TIMEOUT + 3,
    )


async def wait_for_db():
    user = os.getenv("POSTGRES_USER", "postgres")
    password = os.getenv("POSTGRES_PASSWORD", "postgres")
    db_name = os.getenv("POSTGRES_DB", "telegram_bot")
    host = os.getenv("POSTGRES_HOST", "db")
    port = os.getenv("POSTGRES_PORT", "5432")

    dsn = f"postgresql://{user}:{password}@{host}:{port}/{db_name}"

    print(f"🔄 Checking database connection at {host}:{port} "
          f"(connect timeout {CONNECT_TIMEOUT}s, budget {TOTAL_BUDGET}s)...",
          flush=True)

    started = time.monotonic()
    attempt = 0
    last_error = None
    while time.monotonic() - started < TOTAL_BUDGET:
        attempt += 1
        try:
            conn = await _connect(dsn)
            await conn.close()
            print(f"✅ Database is ready! Starting bot... "
                  f"({attempt} attempt(s), {time.monotonic() - started:.0f}s)", flush=True)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:                     # noqa: BLE001 - reported below
            last_error = exc
            waited = time.monotonic() - started
            print(f"⏳ Database not ready yet (attempt {attempt}, "
                  f"{waited:.0f}/{TOTAL_BUDGET:.0f}s): {type(exc).__name__}: {exc}",
                  flush=True)
            await asyncio.sleep(RETRY_DELAY)

    print(f"🚨 Could not connect to database {host}:{port} within {TOTAL_BUDGET:.0f}s "
          f"({attempt} attempts). Last error: {type(last_error).__name__}: {last_error}",
          flush=True)
    print("   This is NOT a database problem: the bot shares the warp container's "
          "network namespace, so a broken tunnel also hides postgres on the docker "
          "subnet.", flush=True)
    print("   Recreate the tunnel AND the bot together (never warp alone):", flush=True)
    print("     docker compose up -d --force-recreate warp routefix bot", flush=True)
    print("   or, on the host, let the watchdog do it:", flush=True)
    print("     bash tools/deploy_voice_fix.sh --apply --restart-warp --force-hung --detach",
          flush=True)
    print("   Exiting so docker's `restart: always` retries instead of hanging forever.",
          flush=True)
    sys.exit(2)


if __name__ == "__main__":
    try:
        asyncio.run(wait_for_db())
    except Exception as exc:                          # noqa: BLE001 - startup guard
        print(f"Error in wait script: {type(exc).__name__}: {exc}", flush=True)
        # Exit 0 to let main.py try (it has its own retries), as before.
        sys.exit(0)
