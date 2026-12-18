"""One active copy of each part of the agent that mustn't run twice (docs/scale.md, step 8).

Two copies of the agent's pod run, so that losing one stops nothing. Most of the agent's work is safe in
both at once: the webhook, and on AWS the relay, claim each piece of work in one statement. But three
parts read their work without claiming it row by row, and two copies would do it twice:
- the housekeeping, which takes back abandoned investigations;
- the decisions loop, which records people's decisions and posts proposals;
- the verifier, which checks applied fixes.

So each of these takes a Postgres advisory lock for its part, on its own connection, before it does
anything, and then does all its work on that connection. In the other copy, the same part stands by,
trying for the lock every TRY_EVERY_SECONDS. Postgres lets go of the lock when the connection ends,
however the copy stopped: deleted, crashed, or cut off (db.KEEPALIVES). The standby then takes it within
seconds.

Because the lock and the work share one connection, a copy that has lost its lock has lost the connection
too, and can't carry on working beside the copy that took over.

The locks use the two-number form, with a first number of their own, so they never meet the
investigations' locks (store.INVESTIGATIONS) or the migration lock (db.py).
"""

import logging
import threading

from psycopg import Connection

ACTIVE = "hashtext('sre_agent.active')"
PARTS = {"housekeeping": 1, "decisions": 2, "verifier": 3}
TRY_EVERY_SECONDS = 2

log = logging.getLogger("sre_agent.active")


def take_turn(connection: Connection, part: str, stopping: threading.Event) -> bool:
    """Wait until this connection holds the part's lock, or until told to stop. Returns whether it holds
    it. The lock is kept until the connection ends."""
    waiting = False
    while not stopping.is_set():
        if connection.execute(f"SELECT pg_try_advisory_lock({ACTIVE}, %s)", (PARTS[part],)).fetchone()[0]:
            log.info("this copy is now the active one for the %s", part)
            return True
        if not waiting:
            log.info("standing by for the %s: another copy is active", part)
            waiting = True
        stopping.wait(TRY_EVERY_SECONDS)
    return False


def holders(connection: Connection) -> dict[str, str]:
    """Which connection holds each part's lock now, by the name it gave Postgres: its pod and the part
    (db.name). A part no copy holds is left out. Ask on a connection in autocommit mode: within one
    transaction, Postgres keeps showing the connections as they were when it first looked.

    Only this database's locks count. Postgres lists every database's locks together, and another database
    on the same server, such as the tests', may hold the same numbers."""
    rows = connection.execute(
        "SELECT l.objid::bigint, a.application_name FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
        " WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 2"
        "   AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        f"   AND l.classid::bigint = ({ACTIVE}::bigint & 4294967295)"
    ).fetchall()
    numbers = {number: part for part, number in PARTS.items()}
    return {numbers[number]: holder for number, holder in rows if number in numbers}
