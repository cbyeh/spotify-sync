"""AWS Lambda entry point for spotify-sync.

Secrets come from SSM Parameter Store (SecureString, free tier) under PARAM_PREFIX:
  <prefix>/client-id, <prefix>/client-secret, <prefix>/refresh-token
If Spotify rotates the refresh token, the new one is written back automatically.

Runs every 10 minutes (Spotify's Development Mode has a daily request quota). To stay cheap, each job first asks "anything new?" (newest like / newest
play / playlist snapshot) and compares it with what it saw last time, stored under
<prefix>/state/. Only when something changed does it read and write playlists.
Invoke with {"full": true} to ignore that and re-check everything (a daily schedule does this),
or {"dry_run": true} to see what would change. {"playback": true} runs only the via = "playback"
jobs (weekly schedule); add "final": true on the last attempt so you get an email if it never ran.

Every run logs how many Spotify Web API requests it sent, plus a running total for the current
24-hour window (kept in <prefix>/state/api-usage), so the quota's real size can be estimated.
"""
import datetime as dt
import gzip
import json
import os
from collections import Counter

import boto3

import spotify_sync

PREFIX = os.environ.get("PARAM_PREFIX", "/spotify-sync").rstrip("/")
LOCK = f"{PREFIX}/lock"
BACKOFF = f"{PREFIX}/state/backoff-until"   # set when Spotify reports QUOTA_EXCEEDED
USAGE = f"{PREFIX}/state/api-usage"          # Spotify requests in the current 24-hour window
USAGE_WINDOW = dt.timedelta(hours=24)        # Spotify's quota appears to be a fixed 24 h window
LOCK_STALE_SECONDS = 360   # longer than the 5-minute function timeout
TOPIC_ARN = os.environ.get("TOPIC_ARN", "")
CACHE_BUCKET = os.environ.get("CACHE_BUCKET", "")   # private bucket for playlist contents (optional)
HISTORY_BUCKET = os.environ.get("HISTORY_BUCKET", "")   # private bucket for the listening-history log (optional)
PLAY_LOG = f"{PREFIX}/state/play-log"        # played_at of the newest play written to HISTORY_BUCKET
ssm = boto3.client("ssm")

_session: spotify_sync.Spotify | None = None   # reused across warm invocations until the token expires


def _load_secrets() -> bool:
    names = {
        f"{PREFIX}/client-id": "SPOTIFY_CLIENT_ID",
        f"{PREFIX}/client-secret": "SPOTIFY_CLIENT_SECRET",
        f"{PREFIX}/refresh-token": "SPOTIFY_REFRESH_TOKEN",
    }
    resp = ssm.get_parameters(Names=list(names), WithDecryption=True)
    missing = resp["InvalidParameters"]
    if missing == [f"{PREFIX}/refresh-token"]:
        return False   # not approved yet
    if missing:
        raise RuntimeError(f"Missing SSM parameters: {missing}")
    for p in resp["Parameters"]:
        os.environ[names[p["Name"]]] = p["Value"]
    return True


def _save_refresh_token(token: str) -> None:
    ssm.put_parameter(Name=f"{PREFIX}/refresh-token", Value=token,
                      Type="SecureString", Overwrite=True)


class SsmState:
    """Last-seen change markers, one String parameter per job under <prefix>/state/."""

    def __init__(self):
        path = f"{PREFIX}/state/"
        self.values = {}
        # GetParametersByPath returns at most 10 parameters per call: follow NextToken to the end.
        kwargs = {"Path": path, "MaxResults": 10}
        while True:
            resp = ssm.get_parameters_by_path(**kwargs)
            for p in resp.get("Parameters", []):
                self.values[p["Name"][len(path):]] = p["Value"]
            if not resp.get("NextToken"):
                break
            kwargs["NextToken"] = resp["NextToken"]
        self.path = path

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str) -> None:
        if self.values.get(key) != value:
            ssm.put_parameter(Name=self.path + key, Value=value, Type="String", Overwrite=True)
            self.values[key] = value


class S3PlaylistCache:
    """Destination playlist contents (snapshot_id + track URIs) persisted across cold starts, so
    big playlists aren't re-read from Spotify (that's what exhausts the daily quota)."""

    def __init__(self, bucket: str):
        self.s3 = boto3.client("s3")
        self.bucket = bucket

    def _key(self, playlist_id: str) -> str:
        return f"cache/{playlist_id}.json.gz"

    def get(self, playlist_id: str) -> dict | None:
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=self._key(playlist_id))["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None
        return json.loads(gzip.decompress(body))

    def put(self, playlist_id: str, entry: dict) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=self._key(playlist_id),
                           Body=gzip.compress(json.dumps(entry).encode()),
                           ContentType="application/json", ContentEncoding="gzip")

    def delete(self, playlist_id: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self._key(playlist_id))


def _acquire_lock() -> bool:
    """Stop two overlapping runs from adding the same tracks twice."""
    now = dt.datetime.now(dt.timezone.utc)
    try:
        ssm.put_parameter(Name=LOCK, Value=now.isoformat(), Type="String", Overwrite=False)
        return True
    except ssm.exceptions.ParameterAlreadyExists:
        held_since = dt.datetime.fromisoformat(ssm.get_parameter(Name=LOCK)["Parameter"]["Value"])
        if (now - held_since).total_seconds() < LOCK_STALE_SECONDS:
            return False
        ssm.put_parameter(Name=LOCK, Value=now.isoformat(), Type="String", Overwrite=True)  # stale: take over
        return True


def _release_lock() -> None:
    try:
        ssm.delete_parameter(Name=LOCK)
    except ssm.exceptions.ParameterNotFound:
        pass


def _notify(subject: str, message: str) -> None:
    if TOPIC_ARN:
        boto3.client("sns").publish(TopicArn=TOPIC_ARN, Subject=subject[:100], Message=message)
    else:
        print(f"::warning::{subject} (no TOPIC_ARN set, so no email)")


def _summary(by: Counter) -> str:
    return ", ".join(f"{k} {v}" for k, v in by.most_common())


def _record_usage(used: Counter, quota_hit: bool = False) -> None:
    """Add this run's Spotify requests to the 24-hour window total and log it. Never fails the run."""
    if not used and not quota_hit:
        return
    try:
        now = dt.datetime.now(dt.timezone.utc)
        try:
            w = json.loads(ssm.get_parameter(Name=USAGE)["Parameter"]["Value"])
        except ssm.exceptions.ParameterNotFound:
            w = None
        if not w or now >= dt.datetime.fromisoformat(w["start"]) + USAGE_WINDOW:
            if w:
                print(f"Spotify requests in the 24 h window from {w['start'][:16]} UTC: {w['calls']} "
                      f"({_summary(Counter(w['by']))}).")
            w = {"start": now.isoformat(timespec="seconds"), "calls": 0, "by": {}}
        by = Counter(w["by"]) + used
        w["calls"] += sum(used.values())
        w["by"] = dict(by)
        ssm.put_parameter(Name=USAGE, Value=json.dumps(w, separators=(",", ":")), Type="String", Overwrite=True)
        msg = (f"Spotify requests: {sum(used.values())} this run, {w['calls']} in the window "
               f"since {w['start'][:16]} UTC")
        if quota_hit:
            print(f"::warning::{msg}; quota exhausted at this total ({_summary(by)}).")
        else:
            print(msg + ".")
    except Exception as e:   # usage tracking is diagnostics only
        print(f"::warning::Couldn't record Spotify usage: {e}")


def _log_plays(sp, s3=None) -> int:
    """Write each new finished play to HISTORY_BUCKET as plays/YYYY/MM/DD/<played_at>.json.
    Uses the recent plays this run already fetched (no extra Spotify request) and never fails the run."""
    items = getattr(sp, "_recent", None)
    if items is None:   # this run didn't look at recent plays (e.g. a playback-only run)
        return 0
    try:
        try:
            logged_until = ssm.get_parameter(Name=PLAY_LOG)["Parameter"]["Value"]
        except ssm.exceptions.ParameterNotFound:
            logged_until = None
        fresh, gap = spotify_sync.new_plays(items, logged_until)
        if gap:
            print(f"::warning::Play log: plays between {logged_until} and {fresh[0]['played_at']} may be "
                  "missing (Spotify only returns the last 50).")
        if not fresh:
            return 0
        s3 = s3 or boto3.client("s3")
        for r in fresh:   # oldest first, so the marker only advances past plays that were written
            s3.put_object(Bucket=HISTORY_BUCKET, Key=spotify_sync.play_key(r["played_at"]),
                          Body=json.dumps(r, ensure_ascii=False).encode(), ContentType="application/json")
        ssm.put_parameter(Name=PLAY_LOG, Value=fresh[-1]["played_at"], Type="String", Overwrite=True)
        print(f"Play log: {len(fresh)} new play{'s' if len(fresh) != 1 else ''} saved.")
        return len(fresh)
    except Exception as e:   # the history log must never break the sync
        print(f"::warning::Couldn't write the play log: {e}")
        return 0


def _config_path() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    # a flat zip has config.toml next to this file; the CDK asset keeps the repo layout (one level up)
    return next(p for p in (os.path.join(here, "config.toml"), os.path.join(here, "..", "config.toml"))
                if os.path.exists(p))


def handler(event, context):
    global _session
    event = event or {}
    dry_run = bool(event.get("dry_run", False))
    full = bool(event.get("full", False))
    playback = bool(event.get("playback", False))
    final = bool(event.get("final", False))
    reverse = str(event.get("reverse") or "")

    # Paused after QUOTA_EXCEEDED: don't contact Spotify at all until the reset.
    try:
        until = dt.datetime.fromisoformat(ssm.get_parameter(Name=BACKOFF)["Parameter"]["Value"])
        if dt.datetime.now(dt.timezone.utc) < until:
            print(f"Spotify quota exhausted; paused until {until:%Y-%m-%d %H:%M} UTC.")
            return {"ok": True, "skipped": "quota", "until": until.isoformat()}
    except ssm.exceptions.ParameterNotFound:
        pass

    if _session is None or _session.expired:
        if not _load_secrets():
            print("Waiting for first Spotify approval; skipping.")
            return {"ok": True, "skipped": "not approved yet"}
        _session = spotify_sync.Spotify.from_env(on_new_refresh_token=_save_refresh_token)

    if CACHE_BUCKET and getattr(_session, "store", None) is None:
        _session.store = S3PlaylistCache(CACHE_BUCKET)

    if not _acquire_lock():
        print("Previous run still in progress; skipping.")
        return {"ok": True, "skipped": "locked"}
    used: Counter = Counter()
    quota_hit = False
    try:
        def run():
            _session.calls = Counter()
            try:
                if reverse:   # one-time: {"reverse": "<playlist id>"} (see newest_first in config.toml)
                    spotify_sync.reverse_playlist(_session, spotify_sync.parse_playlist_id(reverse), dry_run)
                    return []
                return spotify_sync.run_all(_config_path(), dry_run, state=SsmState(), full=full, sp=_session,
                                            playback=playback, final=final, notify=_notify)
            finally:
                used.update(_session.calls)
        try:
            errors = run()
        except spotify_sync.QuotaExceeded as q:
            quota_hit = True
            until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=q.retry_after + 60)
            ssm.put_parameter(Name=BACKOFF, Value=until.isoformat(), Type="String", Overwrite=True)
            print(f"::warning::{q}. Pausing all runs until {until:%Y-%m-%d %H:%M} UTC.")
            return {"ok": True, "skipped": "quota", "until": until.isoformat()}
        if any("-> 401" in e for e in errors):
            # The cached access token predates a re-approval (e.g. new permissions): get a fresh one.
            print("Access token rejected; refreshing and retrying once.")
            if not _load_secrets():
                return {"ok": True, "skipped": "not approved"}
            _session = spotify_sync.Spotify.from_env(on_new_refresh_token=_save_refresh_token)
            if CACHE_BUCKET:
                _session.store = S3PlaylistCache(CACHE_BUCKET)
            errors = run()
        if HISTORY_BUCKET and not dry_run and not reverse:
            _log_plays(_session)
    finally:
        _release_lock()
        _record_usage(used, quota_hit)
    if errors:
        _session = None   # start fresh next time (e.g. if the token was revoked)
        # Raising marks the invocation as failed, which feeds the error alarm.
        raise RuntimeError("; ".join(errors))
    return {"ok": True, "full": full, "playback": playback}
