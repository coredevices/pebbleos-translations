# SPDX-FileCopyrightText: 2026 Core Devices LLC
# SPDX-License-Identifier: Apache-2.0

"""Check whether a Weblate component has remained locked and notify Slack."""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

WEBLATE_ORIGIN = "https://translate.repebble.com"
DEFAULT_COMPONENT = "pebbleos/watch"
DEFAULT_THRESHOLD_MINUTES = 30
ACTION_LOCK = 14
ACTION_UNLOCK = 15
SLACK_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
USER_AGENT = "pebble-language-pack-publisher/0.1"
MAX_RESPONSE_BYTES = 1024 * 1024

_COMPONENT_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

EMPTY_STATE = {
    "locked": False,
    "first_seen_locked_at": None,
    "alerted_lock_key": None,
    "alerted_locked_since": None,
    "alerted_at": None,
}


class NoRedirects(HTTPRedirectHandler):
    """Refuse HTTP redirects so credentials are never forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("HTTP request redirected; refusing to forward credentials")


def parse_component(component):
    """Validate and split a `<project>/<slug>` Weblate component identifier."""
    if not isinstance(component, str) or not _COMPONENT_RE.fullmatch(component):
        raise ValueError("Component must be formatted as '<project>/<slug>'")
    project, slug = component.split("/", 1)
    if project in {".", ".."} or slug in {".", ".."}:
        raise ValueError("Component project and slug cannot be '.' or '..'")
    return project, slug


def parse_timestamp(value):
    """Parse an ISO 8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be a non-empty string")
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone offset")
    return dt.astimezone(timezone.utc)


def format_duration(seconds):
    """Format a non-negative duration in seconds into a compact human string."""
    total = max(0, int(seconds))
    if total < 60:
        return "<1m"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        hours, remainder = divmod(total, 3600)
        minutes = remainder // 60
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, remainder = divmod(total, 86400)
    hours = remainder // 3600
    return f"{days}d {hours}h" if hours else f"{days}d"


def extract_username(user_value):
    """Extract a displayable username from a Weblate user string or API URL."""
    if not isinstance(user_value, str):
        return None
    raw = user_value.strip()
    if not raw:
        return None
    if raw.startswith(("http://", "https://")):
        path = urlparse(raw).path.rstrip("/")
        if not path:
            return None
        name = path.rsplit("/", 1)[-1]
        return name or None
    return raw


def _request_json(request, *, timeout=30):
    with build_opener(NoRedirects).open(request, timeout=timeout) as response:
        data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("HTTP response exceeds maximum allowed size")
    return json.loads(data.decode("utf-8"))


def weblate_get_json(path, token, *, origin=WEBLATE_ORIGIN, timeout=30):
    """Perform an authenticated GET request against Weblate and parse JSON."""
    if not origin.startswith(("http://", "https://")):
        raise ValueError("Weblate origin must use http:// or https://")
    request = Request(
        f"{origin.rstrip('/')}{path}",
        headers={
            "Authorization": f"Token {token}",
            "Accept": "application/json",
            # Cloudflare blocks urllib's default user agent before authentication.
            "User-Agent": USER_AGENT,
        },
    )
    return _request_json(request, timeout=timeout)


def fetch_lock_status(component, token, *, origin=WEBLATE_ORIGIN):
    """Return True if the Weblate component is currently locked, else False."""
    project, slug = parse_component(component)
    path = f"/api/components/{quote(project, safe='')}/{quote(slug, safe='')}/lock/"
    data = weblate_get_json(path, token, origin=origin)
    if not isinstance(data, dict) or not isinstance(data.get("locked"), bool):
        raise TypeError("Unexpected Weblate lock status response")
    return data["locked"]


def fetch_latest_lock_event(component, token, *, origin=WEBLATE_ORIGIN):
    """Fetch the latest component lock event if the component is still locked."""
    project, slug = parse_component(component)
    path = (
        f"/api/components/{quote(project, safe='')}/{quote(slug, safe='')}/changes/"
        f"?action={ACTION_LOCK}&action={ACTION_UNLOCK}"
    )
    try:
        data = weblate_get_json(path, token, origin=origin)
    except HTTPError as exc:
        if exc.code in (403, 404):
            print(
                f"Warning: Weblate changes API returned HTTP {exc.code}; "
                "falling back to cached lock timestamp",
                file=sys.stderr,
            )
            return None
        raise
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise TypeError("Unexpected Weblate changes response")

    candidates = []
    for entry in data["results"]:
        if not isinstance(entry, dict):
            continue
        if entry.get("action") not in (ACTION_LOCK, ACTION_UNLOCK):
            continue
        try:
            ts = parse_timestamp(entry.get("timestamp"))
        except ValueError:
            continue
        entry_id = entry.get("id")
        sort_id = (
            entry_id
            if isinstance(entry_id, int) and not isinstance(entry_id, bool)
            else 0
        )
        candidates.append((ts, sort_id, entry))

    if not candidates:
        return None
    ts, _, newest = max(candidates, key=lambda item: (item[0], item[1]))
    if newest.get("action") != ACTION_LOCK:
        return None
    raw_id = newest.get("id")
    clean_id = (
        raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
    )
    return {
        "id": clean_id,
        "timestamp": ts,
        "user": extract_username(newest.get("user")),
        "details": (
            newest.get("details") if isinstance(newest.get("details"), dict) else {}
        ),
    }


def normalize_state(raw):
    """Return a state dictionary containing only the expected schema keys."""
    if not isinstance(raw, dict):
        return dict(EMPTY_STATE)
    return {
        "locked": raw.get("locked") if isinstance(raw.get("locked"), bool) else False,
        "first_seen_locked_at": (
            raw.get("first_seen_locked_at")
            if isinstance(raw.get("first_seen_locked_at"), str)
            else None
        ),
        "alerted_lock_key": (
            raw.get("alerted_lock_key")
            if isinstance(raw.get("alerted_lock_key"), str)
            else None
        ),
        "alerted_locked_since": (
            raw.get("alerted_locked_since")
            if isinstance(raw.get("alerted_locked_since"), str)
            else None
        ),
        "alerted_at": (
            raw.get("alerted_at") if isinstance(raw.get("alerted_at"), str) else None
        ),
    }


def load_state(path):
    """Load persisted alert state from JSON, resetting cleanly on corrupt data."""
    if path is None or not path.exists():
        return dict(EMPTY_STATE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(
            f"Warning: Ignoring unreadable state file {path}: {exc}",
            file=sys.stderr,
        )
        return dict(EMPTY_STATE)
    if not isinstance(data, dict):
        print(
            f"Warning: Ignoring non-object state file {path}",
            file=sys.stderr,
        )
        return dict(EMPTY_STATE)
    return normalize_state(data)


def save_state(path, state):
    """Persist normalized alert state to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(normalize_state(state), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def evaluate_lock_state(*, locked, lock_event, state, now, threshold_seconds):
    """Determine whether to emit a lock/unlock alert and compute the next state."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now_utc = now.astimezone(timezone.utc)
    old = normalize_state(state)

    if not locked:
        new_state = dict(EMPTY_STATE)
        if old["alerted_lock_key"]:
            locked_since = None
            duration_seconds = None
            if old["alerted_locked_since"]:
                try:
                    locked_since = parse_timestamp(old["alerted_locked_since"])
                    duration_seconds = max(
                        0, int((now_utc - locked_since).total_seconds())
                    )
                except ValueError:
                    locked_since = None
                    duration_seconds = None
            return {
                "action": "notify_unlocked",
                "duration_seconds": duration_seconds,
                "locked_since": locked_since,
                "lock_event": None,
                "state": new_state,
                "state_changed": True,
            }
        return {
            "action": "none",
            "duration_seconds": 0,
            "locked_since": None,
            "lock_event": None,
            "state": new_state,
            "state_changed": new_state != old,
        }

    if lock_event is not None:
        locked_since = lock_event["timestamp"]
        if locked_since.tzinfo is None or locked_since.utcoffset() is None:
            raise ValueError("lock_event timestamp must be timezone-aware")
        locked_since = locked_since.astimezone(timezone.utc)
        lock_key = (
            f"change:{lock_event['id']}"
            if lock_event.get("id") is not None
            else f"ts:{locked_since.isoformat()}"
        )
    else:
        locked_since = None
        if old["locked"] and old["first_seen_locked_at"]:
            try:
                locked_since = parse_timestamp(old["first_seen_locked_at"])
            except ValueError:
                locked_since = None
        if locked_since is None:
            locked_since = now_utc
        lock_key = f"seen:{locked_since.isoformat()}"

    duration_seconds = max(0, int((now_utc - locked_since).total_seconds()))
    old_key = old["alerted_lock_key"]
    already_alerted = bool(
        old_key == lock_key
        or (
            old["locked"]
            and old_key
            and (old_key.startswith("seen:") or lock_key.startswith("seen:"))
        )
    )

    if already_alerted:
        new_state = {
            "locked": True,
            "first_seen_locked_at": old["first_seen_locked_at"]
            or locked_since.isoformat(),
            "alerted_lock_key": old["alerted_lock_key"],
            "alerted_locked_since": old["alerted_locked_since"],
            "alerted_at": old["alerted_at"],
        }
        return {
            "action": "none",
            "duration_seconds": duration_seconds,
            "locked_since": locked_since,
            "lock_event": lock_event,
            "state": new_state,
            "state_changed": new_state != old,
        }

    if duration_seconds >= threshold_seconds:
        new_state = {
            "locked": True,
            "first_seen_locked_at": locked_since.isoformat(),
            "alerted_lock_key": lock_key,
            "alerted_locked_since": locked_since.isoformat(),
            "alerted_at": now_utc.isoformat(),
        }
        return {
            "action": "notify_locked",
            "duration_seconds": duration_seconds,
            "locked_since": locked_since,
            "lock_event": lock_event,
            "state": new_state,
            "state_changed": True,
        }

    new_state = {
        "locked": True,
        "first_seen_locked_at": locked_since.isoformat(),
        "alerted_lock_key": None,
        "alerted_locked_since": None,
        "alerted_at": None,
    }
    return {
        "action": "none",
        "duration_seconds": duration_seconds,
        "locked_since": locked_since,
        "lock_event": lock_event,
        "state": new_state,
        "state_changed": new_state != old,
    }


def component_url(component, origin=WEBLATE_ORIGIN):
    """Build the Weblate web UI URL for a component."""
    project, slug = parse_component(component)
    return (
        f"{origin.rstrip('/')}/projects/{quote(project, safe='')}/"
        f"{quote(slug, safe='')}/"
    )


def format_locked_message(
    component, duration_seconds, locked_since, lock_event, *, origin=WEBLATE_ORIGIN
):
    """Format the Slack alert message when a component stays locked past threshold."""
    since_str = locked_since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    context = f"since {since_str}"
    if lock_event:
        details = lock_event.get("details") or {}
        if details.get("auto") is True:
            context += ", automatically locked by Weblate"
        elif lock_event.get("user"):
            context += f", locked by `{lock_event['user']}`"
    url = component_url(component, origin=origin)
    return (
        f":warning: Weblate `{component}` has been locked for "
        f"*{format_duration(duration_seconds)}* ({context}) — <{url}|view component>"
    )


def format_unlocked_message(component, duration_seconds, *, origin=WEBLATE_ORIGIN):
    """Format the Slack recovery message when an alerted lock is released."""
    url = component_url(component, origin=origin)
    duration_note = (
        f" (was locked for ~{format_duration(duration_seconds)})"
        if duration_seconds is not None
        else ""
    )
    return (
        f":white_check_mark: Weblate `{component}` is unlocked again"
        f"{duration_note} — <{url}|view component>"
    )


def post_slack_message(token, channel, text, *, timeout=30):
    """Post a message to Slack via chat.postMessage and verify `ok`."""
    body = json.dumps({"channel": channel, "text": text}).encode("utf-8")
    request = Request(
        SLACK_POST_MESSAGE_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": USER_AGENT,
        },
    )
    payload = _request_json(request, timeout=timeout)
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        error = (
            payload.get("error", "unknown")
            if isinstance(payload, dict)
            else "invalid_response"
        )
        raise RuntimeError(f"Slack chat.postMessage failed: {error}")
    return payload


def _parse_args(argv):
    default_threshold = DEFAULT_THRESHOLD_MINUTES
    raw_threshold = os.environ.get("LOCK_THRESHOLD_MINUTES", "").strip()
    if raw_threshold:
        try:
            default_threshold = int(raw_threshold)
        except ValueError as exc:
            raise ValueError(
                f"Invalid LOCK_THRESHOLD_MINUTES value: {raw_threshold!r}"
            ) from exc

    github_output_env = os.environ.get("GITHUB_OUTPUT", "").strip()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--component",
        default=os.environ.get("WEBLATE_COMPONENT", DEFAULT_COMPONENT),
        help="Weblate component as '<project>/<slug>'",
    )
    parser.add_argument(
        "--origin",
        default=os.environ.get("WEBLATE_ORIGIN", WEBLATE_ORIGIN),
        help="Weblate base URL",
    )
    parser.add_argument(
        "--threshold-minutes",
        type=int,
        default=default_threshold,
        help="Alert threshold in minutes",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Optional JSON file for deduplicating alerts and tracking unlock recovery",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        default=Path(github_output_env) if github_output_env else None,
        help="Optional GitHub Actions output file",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check status without posting to Slack or writing state",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.threshold_minutes < 0:
        raise ValueError("--threshold-minutes must be non-negative")
    parse_component(args.component)

    weblate_token = os.environ.get("WEBLATE_API_TOKEN", "").strip()
    if not weblate_token:
        raise ValueError("WEBLATE_API_TOKEN is required")

    slack_token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    slack_channel = os.environ.get("SLACK_CHANNEL", "").strip()
    if not args.dry_run:
        if not slack_token:
            raise ValueError("SLACK_BOT_TOKEN is required unless --dry-run is set")
        if not slack_channel:
            raise ValueError("SLACK_CHANNEL is required unless --dry-run is set")

    locked = fetch_lock_status(args.component, weblate_token, origin=args.origin)
    lock_event = (
        fetch_latest_lock_event(args.component, weblate_token, origin=args.origin)
        if locked
        else None
    )
    state = load_state(args.state_file)
    now = datetime.now(timezone.utc)
    result = evaluate_lock_state(
        locked=locked,
        lock_event=lock_event,
        state=state,
        now=now,
        threshold_seconds=args.threshold_minutes * 60,
    )

    action = result["action"]
    state_changed = result["state_changed"]
    duration_text = (
        format_duration(result["duration_seconds"])
        if result["duration_seconds"] is not None
        else "unknown"
    )

    if action == "notify_locked":
        print(
            f"{args.component}: locked for {duration_text} "
            f"(threshold {args.threshold_minutes}m) -> notifying Slack"
        )
        text = format_locked_message(
            args.component,
            result["duration_seconds"],
            result["locked_since"],
            result["lock_event"],
            origin=args.origin,
        )
    elif action == "notify_unlocked":
        print(f"{args.component}: unlocked -> notifying Slack")
        text = format_unlocked_message(
            args.component,
            result["duration_seconds"],
            origin=args.origin,
        )
    elif locked:
        if result["state"]["alerted_lock_key"]:
            print(f"{args.component}: still locked ({duration_text}); already alerted")
        else:
            print(
                f"{args.component}: locked for {duration_text} "
                f"(below {args.threshold_minutes}m threshold)"
            )
        text = None
    else:
        print(f"{args.component}: unlocked")
        text = None

    if text is not None:
        if args.dry_run:
            print(f"[dry-run] Would post to Slack: {text}")
        else:
            post_slack_message(slack_token, slack_channel, text)

    if not args.dry_run and args.state_file is not None and state_changed:
        save_state(args.state_file, result["state"])

    if args.github_output is not None:
        persisted_change = "true" if (state_changed and not args.dry_run) else "false"
        args.github_output.parent.mkdir(parents=True, exist_ok=True)
        with args.github_output.open("a", encoding="utf-8") as fh:
            fh.write(f"action={action}\n")
            fh.write(f"state_changed={persisted_change}\n")


if __name__ == "__main__":
    main()
