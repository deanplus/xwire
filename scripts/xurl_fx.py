"""Bounded public FxTwitter v2 requests and offline Article sidecars."""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import email.utils
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid

_BASE = "https://api.fxtwitter.com/2"
_MAX_RESPONSE = 8 * 1024 * 1024
_ID = re.compile(r"[0-9]{1,20}")
_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
_X_HOSTS = {
    "x.com", "www.x.com", "mobile.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com",
}
_RETRY_HTTP = {408, 500, 502, 503, 504}
_RETRY_CURL = {5, 6, 7, 18, 28, 35, 52, 55, 56, 92}
_DISPLAY_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def display_text(text):
    """Keep raw evidence on disk, removing terminal/bidi controls in display."""
    return _DISPLAY_CONTROL.sub("", text)


def _id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _handle(value):
    return isinstance(value, str) and _HANDLE.fullmatch(value) is not None and value.lower() != "i"


def _text(value):
    if not isinstance(value, str) or not display_text(value).strip():
        raise ValueError("invalid_text")
    # Reject an escaped unpaired UTF-16 surrogate before a UTF-8 page is written.
    value.encode("utf-8")
    return value


def _document(doc):
    if not isinstance(doc, dict) or type(doc.get("code")) is not int or doc["code"] != 200:
        raise ValueError("bad_code")
    return doc


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _bad_constant(value):
    raise ValueError("invalid_json_constant")


def _request(kind, value, deadline, stopped, *, env=None, noproxy=None):
    endpoint = f"profile/id:{value}" if kind == "profile" else f"{kind}/{value}"
    for attempt in range(2):
        if stopped.is_set():
            return None, "rate_limited"
        remaining = deadline - time.monotonic()
        if remaining < 0.05:
            return None, "deadline"
        timeout = min(7.0, remaining)
        try:
            with tempfile.TemporaryDirectory(prefix="xurl-fx-") as tmp:
                body = Path(tmp) / "body"
                cmd = [
                    "curl", "-q", "--silent", "--proto", "=https",
                    "--max-redirs", "0", "--max-filesize", str(_MAX_RESPONSE),
                    "--max-time", str(max(0.01, timeout - 0.02)),
                    "--connect-timeout", str(min(3.0, timeout)),
                ]
                if noproxy is not None:
                    cmd.extend(["--noproxy", noproxy])
                cmd.extend(["--output", str(body), "--write-out", "%{http_code}",
                            f"{_BASE}/{endpoint}"])
                run_kwargs = {"env": env} if env is not None else {}
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                    check=False, **run_kwargs,
                )
                status = proc.stdout.decode("ascii", errors="replace")
                if status == "429":
                    stopped.set()
                    return None, "rate_limited"
                if proc.returncode:
                    if proc.returncode == 63:
                        return None, "too_large"
                    error = "transport"
                    retry = proc.returncode in _RETRY_CURL
                elif status != "200":
                    retry = status.isdigit() and int(status) in _RETRY_HTTP
                    error = "http_" + status if re.fullmatch(r"[0-9]{3}", status) else "bad_http"
                else:
                    with body.open("rb") as fh:
                        payload = fh.read(_MAX_RESPONSE + 1)
                    if len(payload) > _MAX_RESPONSE:
                        return None, "too_large"
                    try:
                        doc = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=_bad_constant)
                    except (ValueError, RecursionError):
                        return None, "bad_json"
                    code = doc.get("code") if isinstance(doc, dict) else None
                    if type(code) is int and code == 429:
                        stopped.set()
                        return None, "rate_limited"
                    if type(code) is int and code == 200:
                        return doc, None
                    retry = type(code) is int and code in _RETRY_HTTP
                    error = "bad_code"
        except subprocess.TimeoutExpired:
            retry, error = True, "timeout"
        except OSError:
            return None, "transport"
        if not retry or attempt:
            return None, error
    return None, "transport"


def fetch_many(kind, ids, seconds=20, *, env=None, noproxy=None):
    """Return (responses, errors), keyed by requested ID; never pass X credentials."""
    if kind not in ("profile", "status", "thread"):
        raise ValueError("invalid_kind")
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid_deadline")
    deadline = time.monotonic() + seconds
    valid, errors, results = [], {}, {}
    for value in dict.fromkeys(ids):
        if _id(value):
            valid.append(value)
        else:
            errors[value] = "invalid_id"
    if not valid:
        return results, errors
    stopped = threading.Event()
    pending = {}
    todo = iter(valid)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        while True:
            while len(pending) < 3 and not stopped.is_set() and time.monotonic() < deadline:
                value = next(todo, None)
                if value is None:
                    break
                pending[pool.submit(_request, kind, value, deadline, stopped,
                                    env=env, noproxy=noproxy)] = value
            if not pending:
                break
            ready, _ = concurrent.futures.wait(
                pending, return_when=concurrent.futures.FIRST_COMPLETED
            )
            for task in ready:
                value = pending.pop(task)
                try:
                    doc, error = task.result()
                except (OSError, ValueError, RecursionError):
                    doc, error = None, "transport"
                if doc is not None:
                    results[value] = doc
                else:
                    errors[value] = error
    for value in todo:
        errors[value] = "rate_limited" if stopped.is_set() else "deadline"
    return results, errors


def _public(item):
    if not isinstance(item, dict):
        raise ValueError("invalid_object")
    if any(item.get(k) for k in ("protected", "private", "withheld", "unavailable", "deleted")):
        raise ValueError("not_public")
    if item.get("visibility") not in (None, "public"):
        raise ValueError("not_public")


def _author(user, uid=None):
    _public(user)
    if (user.get("protected") is not False or not _id(user.get("id"))
            or uid is not None and user["id"] != uid):
        raise ValueError("invalid_author")
    handle = user.get("screen_name")
    if not _handle(handle):
        raise ValueError("invalid_handle")
    if "url" in user and not _x_path(user["url"], f"/{handle}"):
        raise ValueError("mismatched_author_url")
    name = display_text(_text(user.get("name")))
    return {"username": handle, "name": name, "source": "fxtwitter"}


def profile(doc, uid):
    _document(doc)
    if not _id(uid):
        raise ValueError("invalid_id")
    return _author(doc.get("user"), uid)


def _created(row):
    value = row.get("created_at")
    timestamp = row.get("created_timestamp")
    if not isinstance(value, str) or type(timestamp) is not int:
        raise ValueError("invalid_timestamp")
    try:
        created = email.utils.parsedate_to_datetime(value)
        if created.tzinfo is None or created.timestamp() != timestamp:
            raise ValueError("invalid_timestamp")
        return created.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (TypeError, OverflowError, OSError, IndexError) as exc:
        raise ValueError("invalid_timestamp") from exc


def _url(value):
    if not isinstance(value, str) or not value or display_text(value) != value or any(c.isspace() for c in value):
        return None
    try:
        value.encode("utf-8")
        parsed = urlsplit(value)
        if (parsed.scheme in ("https", "http") and parsed.hostname
                and parsed.username is None and parsed.password is None and "@" not in parsed.netloc):
            # Access port to reject malformed ports.
            parsed.port
            return parsed
    except ValueError:
        pass
    return None


def _x_url(value):
    parsed = _url(value)
    if not parsed or parsed.hostname not in _X_HOSTS:
        return None
    port = 443 if parsed.scheme == "https" else 80
    if parsed.netloc.lower() not in (parsed.hostname, f"{parsed.hostname}:{port}"):
        return None
    return parsed


def _x_path(value, expected):
    parsed = _x_url(value)
    return parsed is not None and parsed.path.lower() in (expected.lower(), expected.lower() + "/")


def _incomplete(item):
    keys = (
        "truncated", "is_truncated", "partial", "incomplete", "has_more",
        "hasMore", "has_next", "next_cursor", "nextCursor", "next_cursor_str",
        "next_token", "continuation", "cursor", "next", "pagination",
    )
    meta = item.get("meta")
    return (any(item.get(key) for key in keys)
            or item.get("complete") is False or item.get("is_complete") is False
            or isinstance(meta, dict) and any(meta.get(key) for key in keys))


def _normalized(row, tid, include_quote=True):
    _public(row)
    if (not _id(tid) or row.get("id") != tid or row.get("provider") != "twitter"
            or row.get("type") != "status" or _incomplete(row) or row.get("reposted_by") is not None):
        raise ValueError("invalid_status")
    author = row.get("author")
    info = _author(author)
    if "url" in row and not _x_path(row["url"], f"/{info['username']}/status/{tid}"):
        raise ValueError("mismatched_status_url")
    raw = row.get("raw_text")
    is_note = row.get("is_note_tweet")
    if type(is_note) is not bool:
        raise ValueError("invalid_note")
    if raw is None and not is_note:
        text = _text(row.get("text"))
        raw = {}
    elif isinstance(raw, dict):
        text = _text(raw.get("text"))
    else:
        raise ValueError("invalid_raw_text")
    limits = raw.get("display_text_range")
    if limits is not None:
        if (not isinstance(limits, list) or len(limits) != 2
                or any(type(n) is not int for n in limits)
                or not 0 <= limits[0] <= limits[1] <= len(text.encode("utf-16-le")) // 2):
            raise ValueError("truncated_text")
    urls = []
    facets = raw.get("facets", [])
    if not isinstance(facets, list):
        raise ValueError("bad_facets")
    for facet in facets:
        if not isinstance(facet, dict):
            raise ValueError("bad_facet")
        if facet.get("type") not in ("url", "media"):
            continue
        original, expanded = facet.get("original"), facet.get("replacement")
        if not _url(original) or not _url(expanded):
            raise ValueError("bad_url")
        urls.append({"url": original, "expanded_url": expanded})
    metrics = {}
    for fx_key, official_key in (
        ("likes", "like_count"), ("reposts", "retweet_count"),
        ("quotes", "quote_count"), ("replies", "reply_count"),
        ("bookmarks", "bookmark_count"), ("views", "impression_count"),
    ):
        metric = row.get(fx_key)
        if metric is not None:
            if type(metric) is not int or metric < 0:
                raise ValueError("bad_metric")
            metrics[official_key] = metric
    refs = []
    reply = row.get("replying_to")
    if reply is not None:
        if (not isinstance(reply, dict) or not _id(reply.get("status"))
                or reply["status"] == tid or not _handle(reply.get("screen_name"))):
            raise ValueError("bad_reply")
        if "url" in reply and not _x_path(reply["url"], f"/{reply['screen_name']}/status/{reply['status']}"):
            raise ValueError("mismatched_reply_url")
        refs.append({"type": "replied_to", "id": reply["status"]})
    quote = row.get("quote")
    if quote is not None:
        if not isinstance(quote, dict) or not _id(quote.get("id")) or quote["id"] == tid:
            raise ValueError("bad_quote")
        refs.append({"type": "quoted", "id": quote["id"]})
    tweet = {
        "id": tid, "author_id": author["id"], "text": text,
        "created_at": _created(row), "public_metrics": metrics,
        "entities": {"urls": urls}, "referenced_tweets": refs,
        "conversation_id": "", "provider": "fxtwitter", "fx_author": info,
    }
    if is_note:
        tweet["note_tweet"] = {"text": text, "entities": {"urls": urls}}
    if include_quote and quote is not None:
        try:
            tweet["fx_quote"] = _normalized(quote, quote["id"], include_quote=False)
        except ValueError:
            # The quoted ID is evidence of the relation; a missing/private quote
            # must not make the otherwise public parent unusable.
            pass
    return tweet


def post(doc, tid):
    _document(doc)
    _public(doc)
    if _incomplete(doc):
        raise ValueError("incomplete_status")
    tweet = _normalized(doc.get("status"), tid)
    envelope_author = doc.get("author")
    info = _author(envelope_author, tweet["author_id"])
    if info["username"].lower() != tweet["fx_author"]["username"].lower():
        raise ValueError("mismatched_author")
    return tweet


def thread(doc, root_id, handle):
    _document(doc)
    if not _handle(handle) or _incomplete(doc):
        raise ValueError("invalid_thread")
    root = post(doc, root_id)
    rows = doc.get("thread")
    if not isinstance(rows, list) or len(rows) < 2:
        raise ValueError("short_thread")
    tweets, seen = [], {}
    for row in rows:
        tid = row.get("id") if isinstance(row, dict) else None
        tweet = _normalized(row, tid)
        reply = row.get("replying_to")
        if (tid in seen or tweet["author_id"] != root["author_id"]
                or tweet["fx_author"]["username"].lower() != handle.lower()):
            raise ValueError("mismatched_thread")
        if not tweets:
            if tid != root_id or reply is not None or tweet != root:
                raise ValueError("mismatched_root")
        elif (not reply or reply["status"] not in seen or reply["screen_name"].lower() != handle.lower()
              or seen[reply["status"]] > tweet["created_at"]):
            raise ValueError("broken_thread")
        seen[tid] = tweet["created_at"]
        tweets.append(tweet)
    # A complete returned chain can still omit branches unknown to FxTwitter.
    return tweets


def article_id(tweet):
    """Find a unique direct Article URL in the official raw or merged record."""
    if not isinstance(tweet, dict):
        return None
    urls = []
    note = tweet.get("note_tweet")
    for value in (tweet, note):
        if not isinstance(value, dict):
            continue
        entities = value.get("entities")
        if isinstance(entities, dict) and isinstance(entities.get("urls"), list):
            urls.extend(entity.get("expanded_url") for entity in entities["urls"] if isinstance(entity, dict))
    if isinstance(tweet.get("urls"), list):
        urls.extend(tweet["urls"])
    ids = set()
    for url in urls:
        parsed = _x_url(url)
        if not parsed:
            continue
        match = re.fullmatch(r"/i/article/([0-9]{1,20})/?", parsed.path)
        if match:
            ids.add(match.group(1))
    return next(iter(ids)) if len(ids) == 1 else None


def _article_parts(content):
    # Draft keys are not array offsets. Duplicate keys have no unambiguous target.
    entities = {}
    entries = content.get("entityMap")
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, dict) and type(entry.get("key")) in (str, int):
            key = str(entry["key"])
            entities[key] = None if key in entities else entry.get("value")

    for block in content["blocks"]:
        if block.get("type") != "atomic":
            yield block["text"], None
            continue
        ranges = block.get("entityRanges")
        if not isinstance(ranges, list) or not ranges:
            yield "[UNAVAILABLE]", "article_entity_unavailable"
            continue
        for ref in ranges:
            key = ref.get("key") if isinstance(ref, dict) else None
            entity = entities.get(str(key)) if type(key) in (str, int) else None
            kind = entity.get("type") if isinstance(entity, dict) else None
            if kind == "MARKDOWN":
                data = entity.get("data")
                markdown = data.get("markdown") if isinstance(data, dict) else None
                if isinstance(markdown, str) and markdown.strip():
                    yield markdown, None
                    continue
            elif kind in ("MEDIA", "TWEET"):
                yield f"[{kind}]", "article_non_text"
                continue
            elif kind == "DIVIDER":
                yield "---", "divider"
                continue
            yield "[UNAVAILABLE]", "article_entity_unavailable"


def _article_text(article, expected):
    if not isinstance(article, dict) or article.get("id") != expected or _incomplete(article):
        raise ValueError("mismatched_article")
    title = _text(article.get("title"))
    content = article.get("content")
    blocks = content.get("blocks") if isinstance(content, dict) else None
    if not isinstance(blocks, list) or not blocks or _incomplete(content):
        raise ValueError("missing_blocks")
    if any(not isinstance(b, dict) or (b.get("type") != "atomic"
           and not isinstance(b.get("text"), str)) for b in blocks):
        raise ValueError("bad_block")
    parts, body, issues = [], [], set()
    size = 0
    for piece, issue in _article_parts(content):
        # Repeated references can expand a small JSON response into a huge body.
        size += len(piece.encode("utf-8")) + (2 if parts else 0)
        if size > _MAX_RESPONSE:
            raise ValueError("too_large")
        parts.append(piece)
        if issue is None:
            body.append(piece)
        elif issue != "divider":
            issues.add(issue)
    body_text = _text("\n\n".join(body)).strip()
    preview = article.get("preview_text")
    if isinstance(preview, str) and body_text == preview.strip():
        raise ValueError("missing_body")
    return title, "\n\n".join(parts), sorted(issues)


def _article_keys(tweet):
    expected = article_id(tweet)
    if not expected or not _id(tweet.get("id")) or not _id(tweet.get("author_id")):
        raise ValueError("invalid_article_target")
    return tweet["id"], tweet["author_id"], expected


def _article_dir(out_dir, create=False):
    # Access only a real articles/ child, with descriptor-relative reads/writes.
    # Never follow a sidecar symlink or an articles/ symlink.
    parent = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if create:
            try:
                os.mkdir("articles", dir_fd=parent)
            except FileExistsError:
                pass
        return os.open("articles", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)


def save_article(out_dir, tweet, doc):
    tid, author, expected = _article_keys(tweet)
    normalized = post(doc, tid)
    if normalized["author_id"] != author or article_id(normalized) != expected:
        raise ValueError("mismatched_article_post")
    article = doc["status"].get("article")
    title, text, issues = _article_text(article, expected)
    record = {
        "source": "fxtwitter", "post_id": tid, "author_id": author, "article_id": expected,
        "fetched_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "title": title, "text": text, "article": article, "text_version": 2,
        "partial": bool(issues), "issues": issues,
    }
    _write_article(out_dir, tid, record)
    return record


def _write_article(out_dir, tid, record):
    if not _id(tid) or record.get("post_id") != tid:
        raise ValueError("invalid_article_target")
    try:
        payload = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    except (TypeError, RecursionError) as exc:
        raise ValueError("invalid_article_structure") from exc
    if len(payload) > 2 * _MAX_RESPONSE:
        raise ValueError("too_large")
    directory = _article_dir(out_dir, create=True)
    temporary = f".{tid}.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, f"{tid}.json", src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory)


def read_article(out_dir, tweet):
    try:
        tid, author, expected = _article_keys(tweet)
        directory = _article_dir(out_dir)
        try:
            fd = os.open(f"{tid}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 2 * _MAX_RESPONSE:
                    return None
                payload = stream.read(2 * _MAX_RESPONSE + 1)
        finally:
            os.close(directory)
        if len(payload) > 2 * _MAX_RESPONSE:
            return None
        record = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=_bad_constant)
        if (not isinstance(record, dict) or record.get("source") != "fxtwitter"
                or record.get("post_id") != tid or record.get("author_id") != author
                or record.get("article_id") != expected):
            return None
        fetched = record.get("fetched_at_utc")
        if not isinstance(fetched, str) or not fetched.endswith("Z"):
            return None
        fetched_at = dt.datetime.fromisoformat(fetched[:-1] + "+00:00")
        if fetched_at.utcoffset() != dt.timedelta(0):
            return None
        title, text, issues = _article_text(record.get("article"), expected)
        if title != record.get("title"):
            return None
        if "text_version" not in record:
            # Check the old rendering before upgrading in memory. Summary stays read-only.
            blocks = record["article"]["content"]["blocks"]
            if any(not isinstance(b.get("text"), str) for b in blocks):
                return None
            legacy = "\n\n".join(b["text"] for b in blocks)
            if record.get("text") != _text(legacy) or "partial" in record or "issues" in record:
                return None
            record.update(text=text, text_version=2, partial=bool(issues), issues=issues)
        elif (record["text_version"] != 2 or text != record.get("text")
              or record.get("partial") is not bool(issues) or record.get("issues") != issues):
            return None
        return record
    except (ValueError, OSError, OverflowError, RecursionError):
        return None


# ---------------------------------------------------------------------------
# Stage C: Free FxTwitter user-timeline collection for fx-hybrid list backend
# ---------------------------------------------------------------------------

_CONTRACT_HTTP = frozenset({400, 401, 403, 405, 422})


def _request_endpoint(endpoint, deadline, stopped, *, env=None, noproxy=None):
    """Fetch a bounded public FxTwitter v2 endpoint with 429 circuit breaker."""
    for attempt in range(2):
        if stopped.is_set():
            return None, "rate_limited"
        remaining = deadline - time.monotonic()
        if remaining < 0.05:
            return None, "deadline"
        timeout = min(8.0, remaining)
        try:
            with tempfile.TemporaryDirectory(prefix="xurl-fx-tl-") as tmp:
                body = Path(tmp) / "body"
                cmd = [
                    "curl", "-q", "--silent", "--proto", "=https",
                    "--max-redirs", "0", "--max-filesize", str(_MAX_RESPONSE),
                    "--max-time", str(max(0.01, timeout - 0.02)),
                    "--connect-timeout", str(min(3.0, timeout)),
                ]
                if noproxy is not None:
                    cmd.extend(["--noproxy", noproxy])
                cmd.extend([
                    "--output", str(body), "--write-out", "%{http_code}",
                    f"{_BASE}/{endpoint}",
                ])
                run_kwargs = {"env": env} if env is not None else {}
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                    check=False, **run_kwargs,
                )
                http_code = (proc.stdout or b"").decode("ascii", errors="replace").strip()
                if http_code == "429":
                    stopped.set()
                    return None, "rate_limited"
                if proc.returncode != 0:
                    if proc.returncode == 63:
                        return None, "contract_error:response_too_large"
                    if attempt == 0 and proc.returncode in _RETRY_CURL and not stopped.is_set():
                        time.sleep(min(0.4, max(0.0, deadline - time.monotonic())))
                        continue
                    return None, f"curl_{proc.returncode}"
                if not http_code.isdigit():
                    return None, "contract_error:bad_http_code"
                code_int = int(http_code)
                if code_int in _RETRY_HTTP:
                    if attempt == 0 and not stopped.is_set():
                        time.sleep(min(0.4, max(0.0, deadline - time.monotonic())))
                        continue
                    return None, f"http_{code_int}"
                if code_int in _CONTRACT_HTTP:
                    return None, f"contract_error:http_{code_int}"
                if code_int != 200:
                    return None, f"http_{code_int}"
                with body.open("rb") as fh:
                    raw = fh.read(_MAX_RESPONSE + 1)
                if len(raw) > _MAX_RESPONSE:
                    return None, "contract_error:response_too_large"
                try:
                    doc = json.loads(
                        raw.decode("utf-8"),
                        object_pairs_hook=_unique_object,
                        parse_constant=_bad_constant,
                    )
                except (ValueError, UnicodeDecodeError, OverflowError, RecursionError):
                    return None, "contract_error:bad_json"
                if isinstance(doc, dict) and type(doc.get("code")) is int and doc["code"] == 429:
                    stopped.set()
                    return None, "rate_limited"
                return doc, None
        except subprocess.TimeoutExpired:
            if attempt == 0 and not stopped.is_set():
                continue
            return None, "timeout"
        except OSError:
            return None, "transport"
    return None, "retry_exhausted"


def _parse_fx_created_at(item: dict) -> dt.datetime | None:
    """Parse FxTwitter tweet timestamp into a timezone-aware UTC datetime."""
    ts = item.get("created_timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
        try:
            return dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc)
        except (OSError, OverflowError, ValueError):
            pass
    raw = item.get("created_at")
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        try:
            parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
        except ValueError:
            pass
        try:
            parsed = email.utils.parsedate_to_datetime(s)
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                return parsed.astimezone(dt.timezone.utc)
        except (TypeError, ValueError):
            pass
    return None


def _is_fx_retweet(item: dict, text: str) -> bool:
    if (
        item.get("retweeted_status")
        or item.get("is_retweet")
        or item.get("retweeted_tweet")
        or item.get("reposted_by") is not None
    ):
        return True
    if text.startswith("RT @"):
        return True
    refs = item.get("referenced_tweets")
    if isinstance(refs, list):
        for r in refs:
            if isinstance(r, dict) and r.get("type") == "retweeted":
                return True
    return False


def _is_fx_reply(item: dict) -> bool:
    if (
        item.get("replying_to")
        or item.get("replying_to_status")
        or item.get("in_reply_to_status_id")
        or item.get("in_reply_to_user_id")
    ):
        return True
    refs = item.get("referenced_tweets")
    if isinstance(refs, list):
        for r in refs:
            if isinstance(r, dict) and r.get("type") == "replied_to":
                return True
    return False


def _int_metric(val) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, int) and val >= 0:
        return val
    if isinstance(val, float) and math.isfinite(val) and val >= 0:
        return int(val)
    return 0


def parse_handle_timeline(
    doc,
    handle: str,
    *,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    exclude_replies: bool = True,
    exclude_retweets: bool = True,
) -> dict:
    """Parse an FxTwitter timeline response into X v2-compatible tweets in [start_dt, end_dt).

    Returns a dict with:
      - tweets: list of X v2-compatible tweet dicts inside [start_dt, end_dt)
      - author_entry: optional {author_id, username} mapping discovered from the payload
      - raw_count: total raw items parsed from timeline response
      - oldest_dt: oldest UTC datetime observed across raw items (or None)
      - truncated: True when raw_count > 0 and oldest_dt >= start_dt (timeline page may have missed older in-window tweets)
    """
    if not isinstance(doc, dict):
        raise ValueError("timeline_doc_not_dict")
    _public(doc)
    code = doc.get("code")
    if code is not None and (type(code) is not int or code != 200):
        raise ValueError(f"timeline_bad_code:{code}")

    raw_items = None
    for key in ("tweets", "data", "timeline"):
        cand = doc.get(key)
        if isinstance(cand, list):
            raw_items = cand
            break
    if raw_items is None:
        if isinstance(doc.get("tweet"), dict):
            raw_items = [doc["tweet"]]
        else:
            raise ValueError("timeline_missing_tweets_list")

    start_utc = start_dt.astimezone(dt.timezone.utc)
    end_utc = end_dt.astimezone(dt.timezone.utc)
    tweets: list[dict] = []
    oldest_dt: dt.datetime | None = None
    author_entry: dict[str, str] | None = None
    asserted_authors = set()
    malformed_items = 0

    for item in raw_items:
        if not isinstance(item, dict):
            malformed_items += 1
            continue
        try:
            _public(item)
        except ValueError:
            malformed_items += 1
            continue
        if _incomplete(item):
            malformed_items += 1
            continue
        tid = str(item.get("id") or "")
        if not _id(tid):
            malformed_items += 1
            continue
        created_dt = _parse_fx_created_at(item)
        if created_dt is None:
            malformed_items += 1
            continue
        if oldest_dt is None or created_dt < oldest_dt:
            oldest_dt = created_dt

        raw_text_obj = item.get("raw_text")
        if isinstance(raw_text_obj, dict) and isinstance(raw_text_obj.get("text"), str):
            text = raw_text_obj["text"]
        else:
            text = item.get("text") if isinstance(item.get("text"), str) else ""
        if not text:
            malformed_items += 1
            continue

        is_rt = _is_fx_retweet(item, text)
        if not is_rt:
            raw_author = item.get("author") if isinstance(item.get("author"), dict) else {}
            raw_aid = str(
                raw_author.get("id")
                or raw_author.get("rest_id")
                or item.get("author_id")
                or ""
            )
            raw_reported = raw_author.get("screen_name") or raw_author.get("username") or item.get("username")
            asserted_authors.add((raw_aid, str(raw_reported or "").lstrip("@").lower()))
        if exclude_retweets and is_rt:
            continue
        if exclude_replies and _is_fx_reply(item):
            continue
        if not (start_utc <= created_dt < end_utc):
            continue

        author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
        if author_obj:
            try:
                _public(author_obj)
            except ValueError:
                malformed_items += 1
                continue
        author_id = str(
            author_obj.get("id")
            or author_obj.get("rest_id")
            or item.get("author_id")
            or ""
        )
        screen_name = str(
            author_obj.get("screen_name")
            or author_obj.get("username")
            or item.get("username")
            or handle
        ).strip().lstrip("@")
        if not _handle(screen_name):
            screen_name = handle
        author_name = display_text(str(author_obj.get("name") or "")).strip()
        if _id(author_id) and _handle(screen_name) and author_entry is None:
            author_entry = {
                "author_id": author_id,
                "username": screen_name,
                "name": author_name,
            }

        pm_raw = item.get("public_metrics") if isinstance(item.get("public_metrics"), dict) else {}
        public_metrics = {
            "like_count": _int_metric(pm_raw.get("like_count", item.get("likes", 0))),
            "retweet_count": _int_metric(
                pm_raw.get("retweet_count", item.get("reposts", item.get("retweets", 0)))
            ),
            "reply_count": _int_metric(pm_raw.get("reply_count", item.get("replies", 0))),
            "quote_count": _int_metric(pm_raw.get("quote_count", item.get("quotes", 0))),
            "bookmark_count": _int_metric(pm_raw.get("bookmark_count", item.get("bookmarks", 0))),
            "impression_count": _int_metric(pm_raw.get("impression_count", item.get("views", 0))),
        }

        merged_urls: list[dict] = []
        seen_url_pairs: set[tuple[str, str]] = set()
        raw_entities = item.get("entities")
        if isinstance(raw_entities, dict) and isinstance(raw_entities.get("urls"), list):
            for u_obj in raw_entities["urls"]:
                if isinstance(u_obj, dict):
                    u_orig = u_obj.get("url")
                    u_exp = u_obj.get("expanded_url")
                    key = (str(u_orig or ""), str(u_exp or ""))
                    if key not in seen_url_pairs:
                        seen_url_pairs.add(key)
                        merged_urls.append(dict(u_obj))
        if isinstance(raw_text_obj, dict) and isinstance(raw_text_obj.get("facets"), list):
            for facet in raw_text_obj["facets"]:
                if not isinstance(facet, dict) or facet.get("type") not in ("url", "media"):
                    continue
                original, expanded = facet.get("original"), facet.get("replacement")
                if _url(original) and _url(expanded):
                    key = (original, expanded)
                    if key not in seen_url_pairs:
                        seen_url_pairs.add(key)
                        merged_urls.append({"url": original, "expanded_url": expanded})

        tw_out: dict = {
            "id": tid,
            "text": text,
            "created_at": created_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "public_metrics": public_metrics,
            "username": screen_name,
            "provider": "fxtwitter",
            "fx_author": {
                "username": screen_name,
                "name": author_name,
                "source": "fxtwitter",
            },
            "source_backend": "fxtwitter_timeline",
        }
        if _id(author_id):
            tw_out["author_id"] = author_id
        conv_id = str(item.get("conversation_id") or "")
        if _id(conv_id):
            tw_out["conversation_id"] = conv_id
        if isinstance(item.get("referenced_tweets"), list):
            tw_out["referenced_tweets"] = item["referenced_tweets"]
        if isinstance(raw_entities, dict):
            ent_copy = dict(raw_entities)
            if merged_urls:
                ent_copy["urls"] = merged_urls
            tw_out["entities"] = ent_copy
        elif merged_urls:
            tw_out["entities"] = {"urls": merged_urls}
        if item.get("is_note_tweet") is True:
            tw_out["note_tweet"] = {"text": text, "entities": {"urls": list(merged_urls)}}
        tweets.append(tw_out)

    if len(raw_items) > 0 and malformed_items > 0:
        raise ValueError(
            f"contract_malformed_items:{malformed_items}/{len(raw_items)}"
        )
    doc_incomplete = _incomplete(doc)
    truncated = bool(
        (len(raw_items) > 0 and oldest_dt is not None and oldest_dt >= start_utc)
        or (doc_incomplete and (oldest_dt is None or oldest_dt >= start_utc))
    )
    return {
        "tweets": tweets,
        "author_entry": author_entry,
        "raw_count": len(raw_items),
        "malformed_items": malformed_items,
        "oldest_dt": oldest_dt,
        "asserted_authors": sorted(asserted_authors),
        "truncated": truncated,
    }


def _fetch_one_handle_timeline(
    handle: str,
    *,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    deadline: float,
    stopped: threading.Event,
    try_with_replies: bool = False,
    exclude_replies: bool = True,
    exclude_retweets: bool = True,
    env=None,
    noproxy=None,
    request_fn=None,
) -> tuple[str, dict | None, str | None]:
    req = request_fn or _request_endpoint
    if stopped.is_set():
        return handle, None, "rate_limited"
    endpoints = [f"user/{handle}/tweets"]
    if try_with_replies:
        endpoints.append(f"user/{handle}/tweets?with_replies=1")

    last_err = "unknown"
    for idx, ep in enumerate(endpoints):
        if stopped.is_set():
            return handle, None, "rate_limited"
        doc, err = req(ep, deadline, stopped, env=env, noproxy=noproxy)
        if err is not None:
            last_err = err
            if err == "rate_limited":
                stopped.set()
                return handle, None, "rate_limited"
            if err.startswith("contract_error:"):
                return handle, None, err
            continue
        try:
            parsed = parse_handle_timeline(
                doc,
                handle,
                start_dt=start_dt,
                end_dt=end_dt,
                exclude_replies=exclude_replies,
                exclude_retweets=exclude_retweets,
            )
            if parsed["raw_count"] == 0 and idx + 1 < len(endpoints) and not stopped.is_set():
                continue
            return handle, parsed, None
        except ValueError as exc:
            last_err = f"contract_error:{exc}"
            return handle, None, last_err
    return handle, None, last_err


def fetch_handle_timelines(
    handles: list[str],
    *,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    max_workers: int = 5,
    total_timeout: float = 90.0,
    try_with_replies: bool = False,
    exclude_replies: bool = True,
    exclude_retweets: bool = True,
    env=None,
    noproxy=None,
    request_fn=None,
) -> dict:
    """Concurrently fetch free FxTwitter timelines for a roster of handles.

    Enforces:
      - Bounded concurrency (1..6 workers, default 5).
      - Immediate 429 circuit breaker: stops remaining requests and moves them to failed_handles.
      - Strict [start_dt, end_dt) half-open window & reply/RT filtering.
      - Truncation detection (oldest_dt >= start_dt) for xurl fallback batching.
    """
    clean_handles: list[str] = []
    seen_lower: set[str] = set()
    for h in handles:
        if not isinstance(h, str):
            continue
        cleaned = h.strip().lstrip("@")
        if _handle(cleaned) and cleaned.lower() not in seen_lower:
            seen_lower.add(cleaned.lower())
            clean_handles.append(cleaned)

    workers = max(1, min(int(max_workers), 6))
    deadline = time.monotonic() + max(1.0, float(total_timeout))
    stopped = threading.Event()
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    succeeded_handles: list[str] = []
    failed_handles: list[str] = []
    contract_error_handles: list[str] = []
    truncated_handles: list[str] = []
    errors: dict[str, str] = {}
    tweets_by_id: dict[str, dict] = {}
    authors: dict[str, dict[str, str]] = {}

    handle_evidence = {}
    if not clean_handles:
        return {
            "handle_evidence": {},
            "tweets": [],
            "authors": {},
            "succeeded_handles": [],
            "failed_handles": [],
            "contract_error_handles": [],
            "truncated_handles": [],
            "errors": {},
            "rate_limited": False,
            "total_handles": 0,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(
                _fetch_one_handle_timeline,
                h,
                start_dt=start_dt,
                end_dt=end_dt,
                deadline=deadline,
                stopped=stopped,
                try_with_replies=try_with_replies,
                exclude_replies=exclude_replies,
                exclude_retweets=exclude_retweets,
                env=env,
                noproxy=noproxy,
                request_fn=request_fn,
            ): h
            for h in clean_handles
        }
        results_by_handle: dict[str, tuple[dict | None, str | None]] = {}
        for fut in concurrent.futures.as_completed(future_map):
            h = future_map[fut]
            try:
                _h, parsed, err = fut.result()
                results_by_handle[h] = (parsed, err)
            except Exception as exc:
                results_by_handle[h] = (None, f"worker_error:{type(exc).__name__}")

    for h in clean_handles:
        parsed, err = results_by_handle.get(h, (None, "missing_result"))
        if err is not None or parsed is None:
            err_str = err or "unknown"
            errors[h] = err_str
            if not (err_str in {"rate_limited", "deadline", "timeout", "transport",
                                 "retry_exhausted", "http_404", "http_410"}
                    or err_str in {f"http_{code}" for code in _RETRY_HTTP}
                    or err_str in {f"curl_{code}" for code in _RETRY_CURL}):
                contract_error_handles.append(h)
            else:
                failed_handles.append(h)
            continue
        succeeded_handles.append(h)
        handle_evidence[h.lower()] = dict(raw_count=parsed["raw_count"], in_window=len(parsed["tweets"]),
                                          asserted_authors=parsed["asserted_authors"])
        if parsed.get("truncated"):
            truncated_handles.append(h)
        ae = parsed.get("author_entry")
        if isinstance(ae, dict) and _id(ae.get("author_id")) and _handle(ae.get("username")):
            authors[ae["author_id"]] = {
                "username": ae["username"],
                "name": str(ae.get("name") or ""),
                "source": "fxtwitter",
                "updated_at": now_iso,
            }
        for tw in parsed.get("tweets", []):
            tid = tw.get("id")
            if tid and tid not in tweets_by_id:
                tweets_by_id[tid] = tw

    if (
        len(succeeded_handles) == 0
        and len(failed_handles) > 0
        and all(errors.get(h) in ("http_404", "http_410") for h in failed_handles)
    ):
        for h in failed_handles:
            errors[h] = f"contract_error:all_handles_{errors[h]}"
            contract_error_handles.append(h)
        failed_handles = []

    return {
        "tweets": list(tweets_by_id.values()),
        "handle_evidence": handle_evidence,
        "authors": authors,
        "succeeded_handles": succeeded_handles,
        "failed_handles": failed_handles,
        "contract_error_handles": contract_error_handles,
        "truncated_handles": truncated_handles,
        "errors": errors,
        "rate_limited": stopped.is_set(),
        "total_handles": len(clean_handles),
    }
