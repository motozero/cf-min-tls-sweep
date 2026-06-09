#!/usr/bin/env python3
# ^ Shebang line: tells the OS to run this file with python3 if you make
#   it executable (chmod +x min-tls-sweep.py) and run it as ./min-tls-sweep.py.
#   "/usr/bin/env python3" finds whatever python3 is first on PATH instead of
#   hard-coding a specific install location.

"""
Cloudflare zone-level Minimum TLS Version sweep

Walks every zone in the accounts a Cloudflare API token can see (or just
the accounts you nominate with --account-ids) and PATCHes the per-zone
min_tls_version setting to the value you choose (default "1.2").

This is an example tool. Read it, adapt it, and dry-run it before you let
it loose on production accounts.

Quickstart
----------
    export CLOUDFLARE_API_TOKEN="<token with Zone Settings:Edit + Zone:Read + Account:Read>"

    # 1. See what would change, across every account the token can see
    python min-tls-sweep.py --dry-run

    # 2. Same idea but scoped to specific accounts
    python min-tls-sweep.py --dry-run --account-ids 1234abcd,5678efgh

    # 3. Apply for real, skipping zones already at 1.2
    python min-tls-sweep.py --skip-already-set

    # 4. If you want 1.3 instead of 1.2
    python min-tls-sweep.py --min-tls 1.3 --skip-already-set

API token permissions
---------------------
    - Zone Settings:Edit     (PATCH the setting)
    - Zone:Read              (list zones)
    - Account:Read           (list accounts; not needed if you pass --account-ids)

Docs
----
    Edit zone setting (min_tls_version):
        https://developers.cloudflare.com/api/resources/zones/subresources/settings/methods/edit/
    List zones:
        https://developers.cloudflare.com/api/resources/zones/methods/list/
    List accounts:
        https://developers.cloudflare.com/api/resources/accounts/methods/list/
    Minimum TLS Version (background):
        https://developers.cloudflare.com/ssl/edge-certificates/additional-options/minimum-tls/

Requires
--------
    - Python 3.10+
    - requests  (pip install requests)
"""
# The triple-quoted string above is the "module docstring". When another
# Python program imports this file, that string becomes its __doc__
# attribute. Tools like `python -c "import sweep; help(sweep)"` show it.


# `from __future__ import annotations` makes Python treat all type
# annotations as strings at runtime. Two practical benefits:
#   1. You can write modern syntax like `dict | None` even on older Python
#      versions where that would otherwise be a syntax error.
#   2. Forward references (using a class name before it's defined) work
#      without quoting.
from __future__ import annotations

# Standard library imports. Python convention is: stdlib first, then a
# blank line, then third-party packages, then a blank line, then local
# imports. PEP 8 (the style guide) recommends this ordering.
import argparse  # builds command-line interfaces
import os        # access to environment variables, file paths, etc.
import sys       # access to stderr, exit codes, argv
import time      # sleep() for rate limiting
from typing import Iterator  # type hint for generator functions

# Third-party imports. `requests` is the de-facto Python HTTP client.
# Install it with: pip install requests
import requests


# Module-level constants. By convention these are ALL_CAPS to signal
# "these are configuration values you might tweak, but don't get
# reassigned at runtime."
API_BASE = "https://api.cloudflare.com/client/v4"
DEFAULT_PER_PAGE = 50   # Cloudflare's API caps per_page at 50 for most list endpoints
DEFAULT_TIMEOUT = 30    # seconds; how long requests will wait before giving up


def parse_args() -> argparse.Namespace:
    """Define and parse command-line arguments.

    Returns an argparse.Namespace, which is just a dumb container object.
    After parsing, args.foo gives you the value of --foo.
    """
    # argparse.ArgumentParser is Python's built-in way to handle CLI flags
    # and arguments. It auto-generates --help output and validates input.
    parser = argparse.ArgumentParser(
        description="Set min_tls_version across every zone in the scoped Cloudflare accounts.",
    )

    # add_argument() defines a flag. The first arg is the flag name.
    # `default=...` is what you get if the user doesn't pass it.
    # `help=...` is shown by --help.
    parser.add_argument(
        "--token",
        # os.environ.get("KEY") returns the value of $KEY or None if unset.
        # The plain dict syntax os.environ["KEY"] would raise KeyError instead.
        default=os.environ.get("CLOUDFLARE_API_TOKEN"),
        help="Cloudflare API token. Defaults to $CLOUDFLARE_API_TOKEN.",
    )
    parser.add_argument(
        "--account-ids",
        default=None,
        help=(
            "Comma-separated account IDs to target. "
            "Defaults to every account the token can see."
        ),
    )
    parser.add_argument(
        "--min-tls",
        default="1.2",
        # `choices=[...]` makes argparse reject any value not in this list.
        # User gets a helpful error message automatically.
        choices=["1.0", "1.1", "1.2", "1.3"],
        help='Target minimum TLS version. Defaults to "1.2".',
    )
    parser.add_argument(
        "--dry-run",
        # action="store_true" means the flag is a boolean toggle.
        # Presence of --dry-run sets args.dry_run = True, absence = False.
        action="store_true",
        help="Print intended changes without making any PATCH calls.",
    )
    parser.add_argument(
        "--skip-already-set",
        action="store_true",
        help=(
            "Read each zone's current min_tls_version first and skip if it "
            "already matches the target. Saves PATCH calls on already-correct "
            "zones at the cost of one GET per zone."
        ),
    )
    parser.add_argument(
        "--rate-limit-sleep",
        # type=float coerces the string from the CLI into a float.
        # Without this, argparse would give us a string "0.25" instead of 0.25.
        type=float,
        default=0.25,
        help="Seconds to sleep between write calls. Defaults to 0.25s.",
    )

    # parse_args() reads sys.argv, validates, and returns the Namespace.
    args = parser.parse_args()

    # Sanity check: refuse to run without a token. parser.error() prints
    # the message to stderr and exits with status 2.
    if not args.token:
        parser.error(
            "Cloudflare API token required. Pass --token or export CLOUDFLARE_API_TOKEN."
        )
    return args


def headers(token: str) -> dict:
    """Build the HTTP headers dict every Cloudflare API call needs."""
    # `f"..."` is an f-string. The {token} part is interpolated at runtime.
    # This is the standard way to build strings in modern Python.
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


# `Iterator[dict]` is a type hint that says "this function yields dicts
# one at a time" (i.e., it's a generator). At runtime Python ignores
# annotations, but type checkers like mypy or your editor use them.
def paginate(url: str, token: str, params: dict | None = None) -> Iterator[dict]:
    """Yield every item across all pages of a Cloudflare list endpoint.

    Cloudflare list endpoints (like /zones and /accounts) return one page
    at a time. The response includes a result_info block with total_pages,
    so we keep fetching until we've seen them all.

    Using `yield` makes this a generator: the caller can iterate over it
    one item at a time without loading everything into memory at once.
    """
    # Copy the params dict so we don't mutate the caller's dict.
    # `dict(params or {})` handles params=None gracefully.
    params = dict(params or {})

    # setdefault sets a key only if it's not already set. Lets the caller
    # override per_page if they want, but supplies our default otherwise.
    params.setdefault("per_page", DEFAULT_PER_PAGE)

    page = 1
    while True:
        params["page"] = page

        # requests.get() does an HTTP GET. The library handles URL
        # construction, query string encoding, etc.
        resp = requests.get(
            url,
            headers=headers(token),
            params=params,         # becomes ?per_page=50&page=1&...
            timeout=DEFAULT_TIMEOUT,
        )

        # raise_for_status() raises an exception for 4xx/5xx responses.
        # Better than silently continuing with a broken response body.
        resp.raise_for_status()

        # Parse the JSON response body into a Python dict.
        body = resp.json()

        # Cloudflare's API uses {"success": true/false, "result": ..., "errors": [...]}.
        # Even a 200 response can carry success=False if the request was malformed.
        if not body.get("success"):
            raise RuntimeError(f"API error from {url}: {body.get('errors')}")

        # `yield` hands one item back to the caller and pauses the function.
        # The next time the caller asks for an item, we resume right here.
        # This is how Python generators work.
        for item in body.get("result", []):
            yield item

        # result_info tells us about pagination state.
        # `body.get("result_info") or {}` handles the case where it's missing or None.
        info = body.get("result_info") or {}
        total_pages = info.get("total_pages") or 1

        # If we've reached the last page, `return` ends the generator.
        if page >= total_pages:
            return
        page += 1


def list_accounts(token: str) -> Iterator[dict]:
    """List every account the token has access to."""
    return paginate(f"{API_BASE}/accounts", token)


def list_zones_for_account(account_id: str, token: str) -> Iterator[dict]:
    """List every zone owned by a given account."""
    # `account.id` is the documented query-string filter on the /zones endpoint.
    return paginate(
        f"{API_BASE}/zones",
        token,
        params={"account.id": account_id},
    )


# `-> str | None` says this returns either a string or None.
# (Pre-Python 3.10, you'd write `-> Optional[str]` from `typing.Optional`.)
def get_min_tls(zone_id: str, token: str) -> str | None:
    """Return the zone's current min_tls_version value, or None if it can't be read."""
    resp = requests.get(
        f"{API_BASE}/zones/{zone_id}/settings/min_tls_version",
        headers=headers(token),
        timeout=DEFAULT_TIMEOUT,
    )

    # We don't raise here because "can't read" is a soft failure: the
    # caller treats None as "unknown" and proceeds with the PATCH anyway.
    if resp.status_code != 200:
        return None
    body = resp.json()
    if not body.get("success"):
        return None

    # `(x or {}).get("value")` is a common defensive idiom:
    #   - if body["result"] is None, we use {} instead
    #   - then .get("value") returns None if the key is missing
    # Without this, body["result"]["value"] would crash if result was None.
    return (body.get("result") or {}).get("value")


# `tuple[bool, str]` annotates a tuple of exactly two items.
# At runtime Python doesn't enforce this; it's a hint for humans and tools.
def set_min_tls(zone_id: str, value: str, token: str) -> tuple[bool, str]:
    """PATCH min_tls_version on a zone. Returns (ok, message)."""
    # PATCH is the HTTP verb for partial updates. Cloudflare's settings
    # API uses PATCH for "change this one setting" semantics.
    resp = requests.patch(
        f"{API_BASE}/zones/{zone_id}/settings/min_tls_version",
        headers=headers(token),
        # `json=` automatically serializes the dict to a JSON body AND
        # sets Content-Type: application/json. Easier than json.dumps().
        json={"value": value},
        timeout=DEFAULT_TIMEOUT,
    )

    # Try to parse the JSON body. If the server returned non-JSON (like
    # an HTML error page from a proxy), .json() raises ValueError and
    # we fall back to a bare-bones message.
    try:
        body = resp.json()
    except ValueError:
        return False, f"HTTP {resp.status_code}, no JSON body"

    if resp.status_code == 200 and body.get("success"):
        return True, "ok"

    # Pull the first error message out of the Cloudflare error envelope
    # if there is one; otherwise just stringify the whole body for context.
    errors = body.get("errors") or []
    msg = errors[0].get("message", str(body)) if errors else str(body)
    return False, f"HTTP {resp.status_code}: {msg}"


def main() -> int:
    """Top-level orchestration. Returns a process exit code."""
    args = parse_args()
    token = args.token

    # Decide which accounts to walk.
    if args.account_ids:
        # List comprehension: build a list by transforming/filtering another list.
        # Equivalent to:
        #     account_ids = []
        #     for a in args.account_ids.split(","):
        #         a_stripped = a.strip()
        #         if a_stripped:
        #             account_ids.append(a_stripped)
        account_ids = [a.strip() for a in args.account_ids.split(",") if a.strip()]

        # Build a list of fake account dicts so the loop below can treat
        # supplied IDs the same as discovered ones. We don't actually
        # need the name when the user gave us IDs.
        accounts = [{"id": aid, "name": "(supplied)"} for aid in account_ids]
    else:
        # `file=sys.stderr` writes to stderr instead of stdout. Convention:
        # progress/log messages go to stderr; structured output (that you
        # might pipe to another tool) goes to stdout.
        print("Listing accounts the token can see ...", file=sys.stderr)
        # list(generator) drains the generator into a real list. Useful
        # when we want to know the total count up front.
        accounts = list(list_accounts(token))

    print(f"Targeting {len(accounts)} account(s).", file=sys.stderr)
    if args.dry_run:
        print("DRY RUN. No PATCH calls will be made.", file=sys.stderr)

    # Running counters for the summary at the end.
    total_zones = 0
    changed = 0
    skipped = 0
    failed = 0

    # `list[tuple[str, str, str]]` is the type of a list of 3-string tuples.
    # The `= []` initializes it as an empty list.
    failures: list[tuple[str, str, str]] = []  # (account_id, zone_name, reason)

    # Outer loop: iterate over accounts.
    for account in accounts:
        account_id = account["id"]
        # `.get("name", "(unknown)")` returns the value at "name", or
        # "(unknown)" if the key isn't there.
        account_name = account.get("name", "(unknown)")
        # "\n" inside the string is a literal newline, gives us a blank
        # line above each account header for readability.
        print(f"\n=== Account: {account_name} ({account_id}) ===", file=sys.stderr)

        # Inner loop: iterate over zones for this account.
        # Because list_zones_for_account is a generator, this fetches
        # one page at a time as we go. We don't load all zones at once.
        for zone in list_zones_for_account(account_id, token):
            zone_id = zone["id"]
            zone_name = zone["name"]
            total_zones += 1  # increment counter

            # Annotated local variable: "current is either a string or None,
            # starts as None." Type annotations on locals are optional
            # but useful for documentation.
            current: str | None = None

            if args.skip_already_set:
                current = get_min_tls(zone_id, token)
                if current == args.min_tls:
                    # Use plain stdout for per-zone results so they can be
                    # captured / grepped without progress noise interfering.
                    print(f"  [skip] {zone_name}: already at {current}")
                    skipped += 1
                    # `continue` jumps to the next iteration of the loop.
                    continue

            if args.dry_run:
                # Ternary-style expression:
                #     value_if_condition_else_other
                # Equivalent to: if current is not None: state = current else: state = "unknown"
                state = current if current is not None else "unknown"
                print(
                    f"  [dry-run] {zone_name}: would set min_tls_version -> "
                    f"{args.min_tls} (current: {state})"
                )
                continue

            # Tuple unpacking: the function returns a 2-tuple, and we
            # assign the two elements to two variables in one statement.
            ok, msg = set_min_tls(zone_id, args.min_tls, token)
            if ok:
                print(f"  [ok] {zone_name}: set min_tls_version -> {args.min_tls}")
                changed += 1
            else:
                print(f"  [fail] {zone_name}: {msg}")
                failed += 1
                # .append() adds an item to the end of a list.
                # Here the item is a tuple of three strings.
                failures.append((account_id, zone_name, msg))

            # Sleep between write calls to be polite to the API and avoid
            # hitting rate limits. Cloudflare's API allows ~1200 req/5min.
            if args.rate_limit_sleep > 0:
                time.sleep(args.rate_limit_sleep)

    # Final summary, all to stderr so it doesn't mix with the per-zone
    # results on stdout.
    print("\n=== Summary ===", file=sys.stderr)
    print(f"Accounts scanned: {len(accounts)}", file=sys.stderr)
    print(f"Zones scanned:    {total_zones}", file=sys.stderr)
    print(f"Changed:          {changed}", file=sys.stderr)
    print(f"Skipped:          {skipped}", file=sys.stderr)
    print(f"Failed:           {failed}", file=sys.stderr)

    # Non-zero exit code if anything failed. Lets shell pipelines and CI
    # detect partial success and act accordingly.
    if failures:
        print("\nFailures:", file=sys.stderr)
        for account_id, zone_name, msg in failures:
            print(f"  {account_id} / {zone_name}: {msg}", file=sys.stderr)
        return 1
    return 0


# The classic Python idiom:
#   - if this file is run directly (python min-tls-sweep.py), __name__ is "__main__"
#     and main() runs.
#   - if it's imported as a module (import min_tls_sweep), __name__ is the module
#     name and main() does NOT run. This lets you import the helper functions
#     (set_min_tls, get_min_tls, etc.) without triggering the CLI.
# sys.exit() with an integer sets the process exit status.
if __name__ == "__main__":
    sys.exit(main())
