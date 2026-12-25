"""Observe X payer credit changes around one command. No bearer tokens or raw responses are stored."""
from __future__ import annotations

import contextlib
import datetime as dt
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

KEY = "credit_run_id"
FIELDS = ("total_balance", "prepaid_balance", "free_balance")
RUN_ID = re.compile(r"[a-f0-9]{32}")
_PROFILE_NAME_RE = re.compile(r"\A[A-Za-z0-9_-]{1,48}\Z")


def _is_valid_profile_name(val: object) -> bool:
    return isinstance(val, str) and bool(_PROFILE_NAME_RE.fullmatch(val))
ZERO = Decimal(0)
POST_RATE = Decimal("0.005")
USER_RATE = Decimal("0.01")
DEFAULT_LOW_BALANCE_USD = Decimal("10.0")
_USD_TEXT_RE = re.compile(r"\A(?:\d+(?:\.\d+)?|\.\d+)\Z")

_PROXY_USERINFO_RE = re.compile(r'(?i)\b(https?|socks5h?)://[^\s/"\'`\\]+@')
_AUTH_LINE_RE = re.compile(r"(?i)(\b(?:proxy-)?authorization\s*[:=]\s*[\"']?)(?:bearer|basic|oauth)\b[^\n\r\"']*")
_BEARER_BASIC_RE = re.compile(r"(?i)\b((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=%-]{4,}")
_SECRET_KV_RE = re.compile(
    r'(?i)(\b(?:access_token|refresh_token|client_secret|oauth_token|'
    r'oauth_token_secret|oauth_signature|oauth_consumer_key|'
    r'bearer_token|api_key|api_secret)\s*[:=]\s*["\']?)[^"\'\s,&;}\]\n\r]+'
)
_REACHABLE_HTTP_STATUSES = frozenset({400, 401, 403, 404, 422, 429, 500})


class CreditsTransportError(RuntimeError):
    """Raised when xurl credits probe fails on transport/TLS/proxy/unknown failure."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)


class CreditsProbeTimeoutError(CreditsTransportError):
    """Raised when xurl credits probe times out."""

    def __init__(self, message: str = "credits probe timed out") -> None:
        super().__init__(message, retryable=True)


class CreditsLocalAuthMissingError(ValueError):
    """Raised when xurl --auth app fails locally due to missing app-only bearer token."""


class CreditsReachableUnavailableError(ValueError):
    """Raised when X API responded over TLS, but balance reading is unavailable."""


def _utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def _parse_utc(value):
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except (ValueError, TypeError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    try:
        return parsed.astimezone(dt.timezone.utc)
    except OverflowError:
        return None


def _redact(text):
    if not isinstance(text, str):
        return ""
    s = _PROXY_USERINFO_RE.sub(r"\1://[REDACTED]@", text)
    s = _AUTH_LINE_RE.sub(r"\1[REDACTED]", s)
    s = _BEARER_BASIC_RE.sub(r"\1[REDACTED]", s)
    s = _SECRET_KV_RE.sub(r"\1[REDACTED]", s)
    return s


def _notice(text):
    with contextlib.suppress(Exception):
        print("[X credits] " + _redact(str(text)), file=sys.stderr)


def low_balance_threshold(override=None):
    """Resolve and strictly validate low-balance alert threshold (USD; 0 disables)."""
    if override is not None:
        if isinstance(override, bool):
            raise ValueError("low balance threshold must be a finite nonnegative USD amount")
        if isinstance(override, float) and not math.isfinite(override):
            raise ValueError("low balance threshold must be a finite nonnegative USD amount")
        if isinstance(override, (int, float, Decimal)):
            raw = str(override)
        elif isinstance(override, str):
            raw = override.strip()
        else:
            raise ValueError("low balance threshold must be a finite nonnegative USD amount")
    else:
        raw = os.getenv("XURL_LOW_BALANCE_USD", "").strip()
        if not raw:
            return DEFAULT_LOW_BALANCE_USD
    if not isinstance(override, (int, float, Decimal)) and not _USD_TEXT_RE.fullmatch(raw):
        raise ValueError("XURL_LOW_BALANCE_USD must be a finite nonnegative USD amount")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("XURL_LOW_BALANCE_USD must be a finite nonnegative USD amount") from exc
    if not value.is_finite() or value < ZERO or value > Decimal("1000000000000"):
        raise ValueError("XURL_LOW_BALANCE_USD must be a finite nonnegative USD amount")
    return value


def _money(value):
    if not isinstance(value, Decimal) or not value.is_finite() or abs(value) > 10**12 or value.as_tuple().exponent < -12:
        raise ValueError("invalid USD amount")
    return value


def _balances(data):
    total, prepaid, free = [_money(data[k]) for k in FIELDS]
    if total < 0 or free < 0 or total != max(ZERO, prepaid + free):
        raise ValueError("inconsistent balance")
    return total, prepaid, free


def _parse_json_dict(raw_text):
    stripped = (raw_text or "").strip()
    if not stripped:
        return None
    brace = stripped.find("{")
    if brace < 0:
        return None
    try:
        obj, _ = json.JSONDecoder(parse_float=Decimal, parse_int=Decimal).raw_decode(stripped, brace)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError, RecursionError):
        return None


def _structured_http_status(obj):
    if not isinstance(obj, dict):
        return None
    st = obj.get("status")
    if st is None or isinstance(st, bool):
        return None
    s = str(st).strip()
    if len(s) == 3 and s.isascii() and s.isdigit():
        return int(s)
    return None


def probe(executable, app, env=None):
    """One bounded app-only read, outside the paid-call ledger and retry logic."""
    cmd = [executable]
    if app:
        cmd += ["--app", app]
    cmd += ["--auth", "app", "/2/usage/credits"]
    run_kwargs = {"env": env} if env is not None else {}
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=8, check=False, **run_kwargs)
    except subprocess.TimeoutExpired:
        raise CreditsProbeTimeoutError("credits probe timed out") from None
    except OSError as exc:
        raise CreditsTransportError(f"credits probe launch failed ({type(exc).__name__})") from None

    stdout_text = (
        result.stdout.decode("utf-8", errors="replace")
        if isinstance(result.stdout, (bytes, bytearray))
        else str(result.stdout or "")
    )
    stderr_text = (
        result.stderr.decode("utf-8", errors="replace")
        if isinstance(result.stderr, (bytes, bytearray))
        else str(result.stderr or "")
    )

    if result.returncode:
        objects = [_parse_json_dict(stream) for stream in (stdout_text, stderr_text)]
        for obj in objects:
            code = _structured_http_status(obj)
            if code in _REACHABLE_HTTP_STATUSES and any(
                k in obj for k in ("errors", "title", "detail")
            ):
                raise CreditsReachableUnavailableError("credits unavailable")
        combined = f"{stderr_text}\n{stdout_text}"
        combined_low = combined.lower()
        if not any(obj is not None for obj in objects) and re.search(
            r"auth error:\s*(?:tokennotfound|noauthmethod)\b", combined_low
        ) and "refreshtokenerror" not in combined_low:
            raise CreditsLocalAuthMissingError("credits local app auth missing")
        retryable = not any(obj is not None for obj in objects) and (
            "service unavailable" in combined_low or "bad gateway" in combined_low
        )
        clean = _redact(combined.strip())
        raise CreditsTransportError(
            clean[:240] if clean else f"xurl credits rc={result.returncode}",
            retryable=retryable,
        )

    try:
        payload = json.loads(stdout_text, parse_float=Decimal, parse_int=Decimal)
    except (ValueError, TypeError, RecursionError):
        raise CreditsTransportError("credits probe returned non-JSON response") from None
    if not isinstance(payload, dict):
        raise CreditsTransportError("credits probe returned non-object JSON")
    status = _structured_http_status(payload)
    if "errors" in payload or ("status" in payload and status != 200):
        if status in _REACHABLE_HTTP_STATUSES and any(
            k in payload for k in ("errors", "title", "detail")
        ):
            raise CreditsReachableUnavailableError("credits unavailable")
        raise CreditsTransportError(f"credits probe status={status}")
    data = payload.get("data")
    if not isinstance(data, dict) or not all(k in data for k in FIELDS):
        raise CreditsTransportError("credits probe missing balance fields")
    try:
        amounts = _balances(data)
    except (KeyError, ValueError, TypeError):
        raise CreditsReachableUnavailableError("credits balance malformed") from None
    return {"at": _utc(), **dict(zip(FIELDS, map(str, amounts)))}


def _sample(executable, app, env=None, *, raise_on_transport=False, reachability_check=None):
    if not raise_on_transport:
        try:
            return probe(executable, app, env=env)
        except Exception as exc:
            _notice(f"balance read unavailable ({type(exc).__name__}), continuing with ledger estimates")
            return {"at": _utc(), "error": "unavailable"}

    for attempt in range(2):
        try:
            return probe(executable, app, env=env)
        except CreditsReachableUnavailableError as exc:
            _notice(f"balance read unavailable ({type(exc).__name__}), continuing with ledger estimates")
            return {"at": _utc(), "error": "unavailable"}
        except CreditsLocalAuthMissingError as exc:
            if reachability_check is None:
                raise CreditsTransportError("x_reachability_check_missing") from exc
            ok, reason = reachability_check()
            if not ok:
                raise CreditsTransportError(f"x_reachability_failed:{_redact(str(reason))}")
            _notice(f"balance read unavailable ({type(exc).__name__}), continuing with ledger estimates")
            return {"at": _utc(), "error": "unavailable"}
        except CreditsTransportError as exc:
            if exc.retryable and attempt == 0:
                time.sleep(1.0)
                continue
            raise
        except Exception as exc:
            raise CreditsTransportError(f"credits probe failed ({type(exc).__name__})") from exc
    raise AssertionError("unreachable")


def _unpack(snapshot):
    if not isinstance(snapshot, dict) or not all(isinstance(snapshot.get(k), str) for k in FIELDS):
        raise ValueError("invalid saved balance")
    return _balances({k: Decimal(snapshot[k]) for k in FIELDS})


def _warn_low_balance(snapshot, threshold, app):
    if threshold is None or threshold <= ZERO:
        return
    if not isinstance(snapshot, dict) or "error" in snapshot:
        return
    try:
        total, _, _ = _unpack(snapshot)
    except (ValueError, InvalidOperation):
        return
    if total < threshold:
        at_disp = str(snapshot.get("at") or "")
        _notice(
            f"LOW BALANCE WARNING: total=${total:.2f} < threshold=${threshold:.2f} "
            f"(as of {at_disp}, app={app or 'default'})"
        )


def _evaluate(doc, rows, estimate, gross):
    """Recompute using ledger evidence. Do not trust a saved verdict or print balances."""
    result = {"id": doc["id"], "command": doc["command"], "profile": doc["profile"],
              "app": doc["app"], "started_utc": doc["before"]["at"],
              "finished_utc": doc.get("after", {}).get("at"),
              "estimated_increment_usd": float(estimate), "gross_usd": float(gross),
              "balance_drop_usd": None, "status": "review"}

    def flag(reason):
        result["reason"] = reason
        return result

    if doc["state"] != "finished":
        return flag("in_progress_or_interrupted")
    if not rows:
        return flag("no_request" if doc["row_count"] == 0 else "missing_ledger")
    if doc["row_count"] != len(rows) or any(r.get("app") != doc["app"] for r in rows):
        return flag("ledger_mismatch")
    if "error" in doc["before"] or "error" in doc["after"]:
        return flag("balance_unavailable")
    before, after = _unpack(doc["before"]), _unpack(doc["after"])
    delta = before[0] - after[0]
    result["balance_drop_usd"] = float(delta)
    reserved = [r["res_id"] for r in rows if r["kind"] == "reservation"]
    settled = [r for r in rows if r["kind"] == "settlement"]
    if not reserved or None in reserved or len(set(reserved)) != len(reserved) or (
        len(reserved) != len(settled) or set(reserved) != {r.get("res_id") for r in settled}
    ):
        return flag("unsettled")
    if not doc["app"] or doc["app"] == "default":
        return flag("implicit_app")
    if all(r.get("error") for r in settled):
        return flag("all_requests_failed")
    if not before[0] or not after[0]:
        return flag("balance_floor")
    if any(b > a for a, b in zip(before, after)):
        return flag("balance_component_increased")
    if not delta and gross:
        return flag("zero_change_with_resources")
    if delta == estimate:
        result["status"] = "matched"
    elif (delta > 0 and abs(delta-estimate) == Decimal("0.005") and
          estimate % Decimal("0.01") == Decimal("0.005") and
          all(x[0].as_tuple().exponent >= -2 for x in (before, after))):
        result["status"] = "cent_precision"
    else:
        return flag("unexplained_change")
    return result


def _checksum(doc, rows):
    content = {k: v for k, v in doc.items() if k != "sha256"}
    payload = json.dumps([content, rows], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _evaluate_run(ledger, doc, rows, index):
    # Compare marginal dedup cost in this report directory. Other reports can
    # share already-seen resources, so unmatched deltas retain their own status.
    end = index + len(rows)
    if ledger.entries[index:end] != rows:
        raise ValueError("non-contiguous credit run")
    summarize = ledger.summarize_entries
    start_cost = summarize(ledger.entries[:index])["est_cost_dedup_usd"]
    end_cost = summarize(ledger.entries[:end])["est_cost_dedup_usd"]
    gross = summarize(rows)["est_cost_gross_usd"]
    return _evaluate(doc, rows, Decimal(str(end_cost))-Decimal(str(start_cost)), Decimal(str(gross)))


class CreditWindow:
    """Lazy, one per command. The outer report-directory lock is already held."""
    def __init__(self, out_dir, profile, command, shared_dir, write, *, reachability_check=None):
        self.folder = out_dir / "credit_runs"
        self.profile, self.command = profile, command
        self.shared_dir, self.write = shared_dir, write
        self.reachability_check = reachability_check
        self.id = uuid.uuid4().hex
        self.lock = self.doc = None
        self.env = None
        self.proxy_plan = None
        self.low_balance_threshold = None

    def __enter__(self):
        return self

    def acquire(self):
        if self.lock is not None:
            return
        try:
            wait = float(os.getenv("XURL_CREDIT_LOCK_TIMEOUT", "600"))
            if not math.isfinite(wait) or wait < 0:
                raise ValueError
        except ValueError:
            sys.exit("XURL_CREDIT_LOCK_TIMEOUT must be finite and nonnegative")
        deadline = time.monotonic() + wait
        try:
            self.shared_dir.mkdir(parents=True, exist_ok=True)
            self.lock = (self.shared_dir / ".credits.lock").open("a")
            while True:
                try:
                    fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        sys.exit("Another X daily command holds the credit lock. Timed out before X calls.")
                    time.sleep(min(0.1, remaining))
        except OSError as exc:
            sys.exit(f"Cannot lock X credit window ({type(exc).__name__}). No X call sent.")

    def _save(self):
        try:
            if self.folder.is_symlink():
                raise ValueError("unsafe directory")
            self.folder.mkdir(mode=0o700, exist_ok=True)
            self.folder.chmod(0o700)
            self.write(self.folder / (self.id + ".json"), json.dumps(self.doc, indent=2))
        except Exception as exc:
            _notice(f"could not save balance evidence ({type(exc).__name__})")

    def start(self, ledger, app, executable, *, env=None, threshold=None, reachability_check=None):
        if self.doc is not None:
            if self.app != app:
                sys.exit("Refusing to change X app within a single credit window")
            return
        resolved_threshold = low_balance_threshold() if threshold is None else threshold
        self.low_balance_threshold = resolved_threshold
        self.env = env
        checker = self.reachability_check if reachability_check is None else reachability_check
        # Probe BEFORE assigning self.doc so pre-reservation transport failures
        # leave zero credit_runs receipt and zero ledger reservation.
        before = _sample(
            executable,
            app,
            env=env,
            raise_on_transport=True,
            reachability_check=checker,
        )
        self.ledger, self.index = ledger, len(ledger.entries)
        self.app, self.executable = app, executable
        self.doc = {"id": self.id, "profile": self.profile, "command": self.command,
                    "app": app or "default", "state": "in_progress",
                    "before": before}
        self._save()
        _warn_low_balance(before, self.low_balance_threshold, self.app)

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.doc is not None:
                after = _sample(self.executable, self.app, env=self.env, raise_on_transport=False)
                rows = self.ledger.entries[self.index:]
                self.doc.update(state="finished", after=after, row_count=len(rows))
                self.doc["sha256"] = _checksum(self.doc, rows)
                self._save()
                run = _evaluate_run(self.ledger, self.doc, rows, self.index)
                delta = run["balance_drop_usd"]
                shown = "unavailable" if delta is None else f"{delta:.4f} USD"
                _notice(f"{self.command} {self.id} | account decrease: {shown} | "
                        f"estimated increment: {run['estimated_increment_usd']:.4f} USD | "
                        f"{run['status']} {run.get('reason', '')}".rstrip())
                _warn_low_balance(after, self.low_balance_threshold, self.app)
        except Exception as error:
            _notice(f"could not finalize balance evidence ({type(error).__name__})")
        finally:
            if self.lock is not None:
                with contextlib.suppress(OSError):
                    self.lock.close()


def collect_balance_observations(ledger):
    """Collect strictly validated balance observations from one report directory."""
    folder = ledger.path.parent / "credit_runs"
    report_date = ledger.path.parent.name
    groups = {}
    for row in ledger.entries:
        uid = row.get(KEY)
        if isinstance(uid, str) and RUN_ID.fullmatch(uid):
            groups.setdefault(uid, []).append(row)

    observations = []
    try:
        if folder.is_symlink() or not folder.exists():
            return observations
        files = sorted(folder.glob("*.json"))
    except OSError:
        return observations

    for path in files:
        uid = path.stem
        if not RUN_ID.fullmatch(uid):
            continue
        try:
            if folder.is_symlink() or path.is_symlink():
                continue
            doc = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                continue
            app = doc.get("app")
            state = doc.get("state")
            if (
                doc.get("id") != uid
                or doc.get("command") not in ("fetch", "query", "lookup-users")
                or not _is_valid_profile_name(doc.get("profile"))
                or not isinstance(app, str)
                or not app.strip()
                or state not in ("finished", "in_progress")
                or not isinstance(doc.get("before"), dict)
            ):
                continue
            rows = groups.get(uid, [])
            if state == "finished":
                if doc.get("sha256") != _checksum(doc, rows):
                    continue
                if not isinstance(doc.get("after"), dict):
                    continue
                b_dt = _parse_utc(doc["before"].get("at"))
                a_dt = _parse_utc(doc["after"].get("at"))
                if b_dt is None or a_dt is None or a_dt < b_dt:
                    continue
                snapshots = [doc["before"], doc["after"]]
            else:
                b_dt = _parse_utc(doc["before"].get("at"))
                if b_dt is None:
                    continue
                snapshots = [doc["before"]]

            file_observations = []
            for snap in snapshots:
                at_dt = _parse_utc(snap.get("at"))
                if at_dt is None:
                    continue
                if "error" in snap:
                    if snap["error"] != "unavailable":
                        raise ValueError("invalid saved probe failure")
                    file_observations.append({
                        "app": app,
                        "report_date": report_date,
                        "credit_run_id": uid,
                        "receipt_state": state,
                        "at_dt": at_dt,
                        "at_str": str(snap["at"]),
                        "valid": False,
                        "total": None,
                    })
                else:
                    total, _, _ = _unpack(snap)
                    file_observations.append({
                        "app": app,
                        "report_date": report_date,
                        "credit_run_id": uid,
                        "receipt_state": state,
                        "at_dt": at_dt,
                        "at_str": str(snap["at"]),
                        "valid": True,
                        "total": total,
                    })
            observations.extend(file_observations)
        except Exception:
            continue
    return observations


def summarize_balance_alerts(observations, *, scope, low_balance_usd=None):
    """Aggregate validated balance snapshots per app without summing across apps."""
    threshold = low_balance_threshold(low_balance_usd)
    grouped = {}
    for obs in observations:
        grouped.setdefault(obs["app"], []).append(obs)

    by_app = {}
    valid_meta = {}
    for app_name in sorted(grouped):
        items = grouped[app_name]
        valids = [x for x in items if x["valid"]]
        latest_attempt = max(
            items,
            key=lambda x: (x["at_dt"], 1 if x["receipt_state"] == "finished" else 0, x["credit_run_id"]),
        )
        if valids:
            latest_valid = max(
                valids,
                key=lambda x: (x["at_dt"], 1 if x["receipt_state"] == "finished" else 0, x["credit_run_id"]),
            )
            latest_failed = bool(
                not latest_attempt["valid"] and latest_attempt["at_dt"] > latest_valid["at_dt"]
            )
            if threshold == ZERO:
                st = "disabled"
            elif latest_valid["total"] < threshold:
                st = "low"
            else:
                st = "ok"
            by_app[app_name] = {
                "status": st,
                "total_balance_usd": float(latest_valid["total"]),
                "observed_at_utc": latest_valid["at_str"],
                "report_date": latest_valid["report_date"],
                "credit_run_id": latest_valid["credit_run_id"],
                "receipt_state": latest_valid["receipt_state"],
                "latest_probe_failed": latest_failed,
            }
            valid_meta[app_name] = (latest_valid["total"], latest_valid["at_dt"])
        else:
            st = "unavailable"
            by_app[app_name] = {
                "status": st,
                "total_balance_usd": None,
                "observed_at_utc": None,
                "report_date": latest_attempt["report_date"],
                "credit_run_id": latest_attempt["credit_run_id"],
                "receipt_state": latest_attempt["receipt_state"],
                "latest_probe_failed": True,
            }

    low_apps = sorted(a for a, v in by_app.items() if v["status"] == "low")
    chosen_app = None
    if threshold == ZERO:
        top_status = "disabled"
        if valid_meta:
            chosen_app = max(valid_meta, key=lambda a: (valid_meta[a][1], a))
    elif low_apps:
        top_status = "low"
        # Pick lowest balance among low apps (tie-break: newest observation) so top-level
        # total_balance_usd never contradicts status=="low".
        chosen_app = min(
            low_apps,
            key=lambda a: (valid_meta[a][0], -valid_meta[a][1].timestamp(), a),
        )
    elif valid_meta:
        top_status = "ok"
        chosen_app = max(valid_meta, key=lambda a: (valid_meta[a][1], a))
    else:
        top_status = "unavailable"

    if chosen_app is not None:
        chosen = by_app[chosen_app]
        return {
            "scope": scope,
            "threshold_usd": float(threshold),
            "status": top_status,
            "total_balance_usd": chosen["total_balance_usd"],
            "observed_at_utc": chosen["observed_at_utc"],
            "app": chosen_app,
            "report_date": chosen["report_date"],
            "credit_run_id": chosen["credit_run_id"],
            "receipt_state": chosen["receipt_state"],
            "latest_probe_failed": chosen["latest_probe_failed"],
            "low_apps": low_apps,
            "by_app": by_app,
        }

    return {
        "scope": scope,
        "threshold_usd": float(threshold),
        "status": top_status,
        "total_balance_usd": None,
        "observed_at_utc": None,
        "app": None,
        "report_date": None,
        "credit_run_id": None,
        "receipt_state": None,
        "latest_probe_failed": any(v["latest_probe_failed"] for v in by_app.values()),
        "low_apps": low_apps,
        "by_app": by_app,
    }


def format_balance_alert_warning(alert):
    if not isinstance(alert, dict) or alert.get("status") != "low":
        return None
    total = alert.get("total_balance_usd")
    threshold = alert.get("threshold_usd")
    app = alert.get("app") or "default"
    at = alert.get("observed_at_utc") or "unknown"
    low_apps = alert.get("low_apps") or []
    extra = []
    if len(low_apps) > 1:
        extra.append(f"low_apps={','.join(low_apps)}")
    if alert.get("latest_probe_failed"):
        extra.append("newer probe failed")
    suffix = f" ({'; '.join(extra)})" if extra else ""
    return (
        f"LOW BALANCE WARNING: total=${float(total):.2f} < threshold=${float(threshold):.2f} "
        f"(as of {at}, app={app}){suffix}"
    )


def _entry_app(row):
    if not isinstance(row, dict):
        return "default"
    return str(row.get("app") or "default")


def _is_settlement(row):
    return isinstance(row, dict) and row.get("kind") != "reservation"


def _extract_row_resources(row):
    """Extract billable (utc_day, kind, id) tuples matching CostLedger.summarize_entries()."""
    if not _is_settlement(row) or row.get("error"):
        return []
    day = str(row.get("utc_day") or "")
    out = []
    for pid in row.get("post_ids") or ():
        out.append((day, "post", str(pid)))
    for uid in row.get("user_ids") or ():
        out.append((day, "user", str(uid)))
    return out


def _cost_resources(resources):
    return sum((POST_RATE if kind == "post" else USER_RATE for _day, kind, _rid in resources), ZERO)


def _count_relevant_unsettled(entries_scope, settled_ids, run_app, run_days, run_finished_dt):
    count = 0
    for row in entries_scope:
        if not isinstance(row, dict) or row.get("kind") != "reservation":
            continue
        rid = row.get("res_id")
        if rid and str(rid) in settled_ids:
            continue
        if _entry_app(row) not in (run_app, "default"):
            continue
        r_day = str(row.get("utc_day") or "")
        r_ts = _parse_utc(row.get("ts_utc"))
        if r_day in run_days or r_ts is None:
            count += 1
        elif run_finished_dt is not None and r_ts <= run_finished_dt:
            count += 1
    return count


def _inspect_dir_receipts(dir_path, entries):
    """Enumerate both ledger credit_run_id groups and credit_runs/*.json files strictly."""
    folder = dir_path / "credit_runs"
    groups, offsets = {}, {}
    invalid_run_id_rows = False
    for idx, row in enumerate(entries):
        if not isinstance(row, dict):
            invalid_run_id_rows = True
            continue
        if KEY not in row:
            continue
        uid = row.get(KEY)
        if not isinstance(uid, str) or not RUN_ID.fullmatch(uid):
            invalid_run_id_rows = True
            continue
        offsets.setdefault(uid, idx)
        groups.setdefault(uid, []).append(row)

    file_ids = set()
    folder_damaged = invalid_run_id_rows
    try:
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            folder_damaged = True
        elif folder.exists():
            for file in folder.glob("*.json"):
                if RUN_ID.fullmatch(file.stem):
                    file_ids.add(file.stem)
                else:
                    folder_damaged = True
    except OSError:
        folder_damaged = True

    verified_runs = {}
    zero_request_runs = set()
    damaged_runs = set()
    in_progress_apps = set()
    for uid in sorted(set(groups) | file_ids):
        rows = groups.get(uid, [])
        path = folder / (uid + ".json")
        doc = None
        try:
            if folder.is_symlink() or path.is_symlink():
                raise ValueError("unsafe receipt")
            doc = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(doc, dict)
                    or doc.get("id") != uid
                    or doc.get("command") not in ("fetch", "query", "lookup-users")
                    or not _is_valid_profile_name(doc.get("profile"))
                    or not isinstance(doc.get("app"), str) or not doc["app"].strip()
                    or not isinstance(doc.get("before"), dict)):
                raise ValueError("invalid receipt structure")
            before_dt = _parse_utc(doc["before"].get("at"))
            if before_dt is None:
                raise ValueError("invalid before timestamp")
            state = doc.get("state")
            if state == "in_progress":
                in_progress_apps.add(_entry_app(doc))
                damaged_runs.add(uid)
                continue
            if state != "finished":
                raise ValueError("invalid state")
            if doc.get("sha256") != _checksum(doc, rows):
                raise ValueError("checksum mismatch")
            rc = doc.get("row_count")
            if type(rc) is not int or rc < 0:
                raise ValueError("invalid row_count")
            if rc == 0 and len(rows) == 0:
                zero_request_runs.add(uid)
                continue
            if rc != len(rows) or not rows:
                raise ValueError("missing or mismatched ledger rows")
            start_idx = offsets[uid]
            if entries[start_idx : start_idx + len(rows)] != rows:
                raise ValueError("non-contiguous run")
            if any(r.get("app") != doc["app"] for r in rows):
                raise ValueError("app mismatch")
            after_obj = doc.get("after")
            after_dt = _parse_utc(after_obj.get("at")) if isinstance(after_obj, dict) else None
            if after_dt is None or before_dt > after_dt:
                raise ValueError("invalid after timestamp")
            verified_runs[uid] = (doc, rows, before_dt, after_dt)
        except Exception:
            damaged_runs.add(uid)

    return {
        "folder_damaged": folder_damaged,
        "verified_runs": verified_runs,
        "zero_request_runs": zero_request_runs,
        "damaged_runs": damaged_runs,
        "in_progress_apps": in_progress_apps,
    }


def _load_sibling_dir(sib_dir):
    ledger_path = sib_dir / "cost_ledger.jsonl"
    try:
        if ledger_path.is_symlink():
            return {"ledger_damaged": True, "entries": [], "receipts": None}
        if ledger_path.exists():
            lines = [line for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            entries = [json.loads(line) for line in lines]
            for row in entries:
                if not isinstance(row, dict) or row.get("kind", "settlement") not in ("reservation", "settlement"):
                    raise ValueError("invalid ledger row")
                dt.date.fromisoformat(row["utc_day"])
                for key in ("post_ids", "user_ids"):
                    ids = row.get(key, [])
                    if not isinstance(ids, list) or any(
                        type(i) not in (str, int) or not str(i) for i in ids
                    ):
                        raise ValueError("invalid resource list")
        else:
            entries = []
    except Exception:
        return {"ledger_damaged": True, "entries": [], "receipts": None}
    receipts = _inspect_dir_receipts(sib_dir, entries)
    return {"ledger_damaged": False, "entries": entries, "receipts": receipts}


def _match_kind(delta, estimate, before, after):
    if delta == estimate:
        return "exact"
    if (delta > ZERO and abs(delta - estimate) == Decimal("0.005")
            and estimate % Decimal("0.01") == Decimal("0.005")
            and all(x[0].as_tuple().exponent >= -2 for x in (before, after))):
        return "cent_precision"
    return "unexplained"


def _cross_directory_utc_dedup(ledger, doc, rows, index, run_result, standard_dirs, sibling_cache, local_receipts):
    if run_result.get("status") != "review":
        return None
    if run_result.get("reason") not in ("unexplained_change", "zero_change_with_resources"):
        return None
    run_app = doc.get("app")
    if not run_app or run_app == "default" or run_result.get("balance_drop_usd") is None:
        return None
    run_started_dt = _parse_utc((doc.get("before") or {}).get("at"))
    run_finished_dt = _parse_utc((doc.get("after") or {}).get("at"))
    if run_started_dt is None or run_finished_dt is None or run_started_dt > run_finished_dt:
        return None
    before, after = _unpack(doc["before"]), _unpack(doc["after"])
    delta = before[0] - after[0]

    run_all = set()
    run_days = set()
    res_day_in_run = {}
    midnight_ambiguous = run_started_dt.date() != run_finished_dt.date()
    for row in rows:
        if row.get("kind") == "reservation" and row.get("res_id"):
            res_day_in_run[str(row["res_id"])] = str(row.get("utc_day") or "")
        elif _is_settlement(row) and not row.get("error"):
            rid = row.get("res_id")
            r_day = str(row.get("utc_day") or "")
            if rid and str(rid) in res_day_in_run and res_day_in_run[str(rid)] != r_day:
                midnight_ambiguous = True
            for res in _extract_row_resources(row):
                run_all.add(res)
                if res[0]:
                    run_days.add(res[0])
    if not run_all or not run_days:
        return None

    local_prior = set()
    local_prefix = ledger.entries[:index]
    settled_ids = {
        str(r["res_id"]) for r in ledger.entries if _is_settlement(r) and r.get("res_id")
    }
    unattributed_same_dir = False
    for row in local_prefix:
        if not _is_settlement(row) or row.get("error"):
            continue
        r_app = _entry_app(row)
        r_day = str(row.get("utc_day") or "")
        if r_app == run_app:
            local_prior.update(_extract_row_resources(row))
        elif r_app == "default" and r_day in run_days and _extract_row_resources(row):
            unattributed_same_dir = True

    run_new = run_all - local_prior
    if not run_new:
        return None
    single_dir_est = _cost_resources(run_new)

    unsettled_same_dir_count = _count_relevant_unsettled(
        local_prefix, settled_ids, run_app, run_days, run_finished_dt
    )
    unsettled_same_dir = unsettled_same_dir_count > 0
    damaged_same_dir = (
        local_receipts["folder_damaged"]
        or bool(local_receipts["damaged_runs"])
        or unattributed_same_dir
    )

    local_dir = ledger.path.parent.resolve()
    other_prior = {}  # resource -> (earliest_dt, dir_label)
    unsettled_other_dirs = False
    concurrent_other_dirs = False
    damaged_other_ledgers = 0

    for sib_dir in sorted(standard_dirs - {local_dir}):
        if sib_dir not in sibling_cache:
            sibling_cache[sib_dir] = _load_sibling_dir(sib_dir)
        info = sibling_cache[sib_dir]
        dir_label = f"{sib_dir.parent.name}/{sib_dir.name}"
        if info["ledger_damaged"]:
            damaged_other_ledgers += 1
            continue
        sib_entries = info["entries"]
        sib_receipts = info["receipts"]
        dir_has_damage = sib_receipts["folder_damaged"]

        # A damaged receipt cannot establish the time range of all missing rows.
        if sib_receipts["damaged_runs"]:
            dir_has_damage = True
        if sib_receipts["in_progress_apps"] & {run_app, "default"}:
            unsettled_other_dirs = True

        # Pair reservations across full sibling ledger
        sib_settled_ids = {
            str(r["res_id"]) for r in sib_entries if _is_settlement(r) and r.get("res_id")
        }
        sib_res_day = {
            str(r["res_id"]): str(r.get("utc_day") or "")
            for r in sib_entries
            if r.get("kind") == "reservation" and r.get("res_id")
        }
        if _count_relevant_unsettled(sib_entries, sib_settled_ids, run_app, run_days, run_finished_dt) > 0:
            unsettled_other_dirs = True

        # Branch A: verified modern runs (never fall back to ts_utc for damaged modern runs)
        for uid, (sdoc, srows, sb_dt, sa_dt) in sib_receipts["verified_runs"].items():
            if sdoc["app"] != run_app:
                continue
            if sa_dt <= run_started_dt:
                matched_any = False
                for row in srows:
                    if not _is_settlement(row) or row.get("error"):
                        continue
                    r_day = str(row.get("utc_day") or "")
                    if r_day not in run_days:
                        continue
                    matched_any = True
                    rid = row.get("res_id")
                    if rid and str(rid) in sib_res_day and sib_res_day[str(rid)] != r_day:
                        midnight_ambiguous = True
                    for res in _extract_row_resources(row):
                        prev = other_prior.get(res)
                        cand = (sa_dt, dir_label)
                        if prev is None or cand < prev:
                            other_prior[res] = cand
                if matched_any and sb_dt.date() != sa_dt.date():
                    midnight_ambiguous = True
            elif sb_dt < run_finished_dt:
                concurrent_other_dirs = True

        # Branch B: valid legacy rows (no credit_run_id)
        for row in sib_entries:
            if KEY in row:
                continue
            if not _is_settlement(row) or row.get("error"):
                continue
            r_day = str(row.get("utc_day") or "")
            if r_day not in run_days:
                continue
            r_resources = _extract_row_resources(row)
            if not r_resources:
                continue
            r_app = _entry_app(row)
            if r_app == "default":
                dir_has_damage = True
                continue
            if r_app != run_app:
                continue
            raw_ts = row.get("ts_utc")
            r_ts = _parse_utc(raw_ts)
            if r_ts is None or r_ts.date().isoformat() != r_day:
                dir_has_damage = True
                continue
            has_fraction = isinstance(raw_ts, str) and "." in raw_ts
            is_prior = (r_ts <= run_started_dt) if has_fraction else (
                run_started_dt - r_ts >= dt.timedelta(seconds=1)
            )
            if is_prior:
                rid = row.get("res_id")
                if rid and str(rid) in sib_res_day and sib_res_day[str(rid)] != r_day:
                    midnight_ambiguous = True
                for res in r_resources:
                    prev = other_prior.get(res)
                    cand = (r_ts, dir_label)
                    if prev is None or cand < prev:
                        other_prior[res] = cand
            elif r_ts < run_finished_dt:
                concurrent_other_dirs = True

        if dir_has_damage:
            damaged_other_ledgers += 1

    overlap = run_new & set(other_prior)
    if not overlap:
        return None
    cross_dir_est = _cost_resources(run_new - overlap)
    overlap_usd = single_dir_est - cross_dir_est
    if overlap_usd <= ZERO:
        return None

    overlap_posts = sum(1 for _d, kind, _id in overlap if kind == "post")
    overlap_users = sum(1 for _d, kind, _id in overlap if kind == "user")
    by_source = {}
    for res in sorted(overlap):
        _ts, src_dir = other_prior[res]
        bucket = by_source.setdefault(src_dir, {"dir": src_dir, "posts": 0, "users": 0})
        if res[1] == "post":
            bucket["posts"] += 1
        else:
            bucket["users"] += 1
    overlap_sources = sorted(by_source.values(), key=lambda x: x["dir"])

    kind = _match_kind(delta, cross_dir_est, before, after)
    explains = kind in ("exact", "cent_precision")
    evidence_complete = (
        not unsettled_same_dir
        and not unsettled_other_dirs
        and not concurrent_other_dirs
        and not damaged_same_dir
        and damaged_other_ledgers == 0
        and not midnight_ambiguous
    )
    return {
        "scope": "standard_profiles_prior_same_app_utc_day",
        "estimated_increment_usd": float(cross_dir_est),
        "overlap_posts": overlap_posts,
        "overlap_users": overlap_users,
        "overlap_usd": float(overlap_usd),
        "explains_balance_drop": explains,
        "match_kind": kind,
        "evidence_complete": evidence_complete,
        "evidence_scope": "visible_local_standard_ledgers_only",
        "overlap_sources": overlap_sources,
        "unsettled_same_dir": unsettled_same_dir,
        "unsettled_same_dir_count": unsettled_same_dir_count,
        "unsettled_other_dirs": unsettled_other_dirs,
        "concurrent_other_dirs": concurrent_other_dirs,
        "damaged_same_dir": damaged_same_dir,
        "damaged_other_ledgers": damaged_other_ledgers,
        "midnight_ambiguous": midnight_ambiguous,
    }


def report(ledger, low_balance_usd=None, *, extra_roots=None):
    """Offline reconciliation. Missing or incomplete evidence never becomes a zero bill."""
    folder = ledger.path.parent / "credit_runs"
    groups, offsets = {}, {}
    legacy = 0
    for i, row in enumerate(ledger.entries):
        uid = row.get(KEY)
        if not isinstance(uid, str) or not RUN_ID.fullmatch(uid):
            legacy += 1
            continue
        offsets.setdefault(uid, i)
        groups.setdefault(uid, []).append(row)
    ids = set(groups)
    damaged = False
    try:
        if folder.is_symlink():
            raise ValueError("unsafe directory")
        if folder.exists():
            for file in folder.glob("*.json"):
                if RUN_ID.fullmatch(file.stem):
                    ids.add(file.stem)
                else:
                    damaged = True
    except (OSError, ValueError):
        damaged = True

    standard_dirs = set()
    if extra_roots:
        for root in extra_roots:
            try:
                for cand in Path(root).glob("????-??-??"):
                    if cand.is_dir() and not cand.is_symlink():
                        standard_dirs.add(cand.resolve())
            except OSError:
                continue
    local_dir = ledger.path.parent.resolve()
    cross_enabled = local_dir in standard_dirs
    sibling_cache = {}
    local_receipts = None

    runs = []
    for uid in sorted(ids):
        try:
            path = folder / (uid + ".json")
            if folder.is_symlink() or path.is_symlink():
                raise ValueError("unsafe evidence")
            doc = json.loads(path.read_text(encoding="utf-8"))
            if doc["id"] != uid or doc["command"] not in ("fetch", "query", "lookup-users") or (
                not _is_valid_profile_name(doc.get("profile")) or not isinstance(doc["app"], str)
                or not isinstance(doc["before"]["at"], str)
            ):
                raise ValueError("invalid evidence")
            rows = groups.get(uid, [])
            if doc["state"] == "finished" and doc.get("sha256") != _checksum(doc, rows):
                raise ValueError("damaged receipt or ledger")
            run = _evaluate_run(ledger, doc, rows, offsets.get(uid, 0))
            if (cross_enabled
                    and run.get("status") == "review"
                    and run.get("reason") in ("unexplained_change", "zero_change_with_resources")):
                if local_receipts is None:
                    local_receipts = _inspect_dir_receipts(local_dir, ledger.entries)
                aux = _cross_directory_utc_dedup(
                    ledger,
                    doc,
                    rows,
                    offsets.get(uid, 0),
                    run,
                    standard_dirs,
                    sibling_cache,
                    local_receipts,
                )
                if aux is not None:
                    run["cross_directory_utc_dedup"] = aux
            runs.append(run)
        except Exception:
            runs.append({"id": uid, "status": "review", "reason": "missing_or_invalid_evidence",
                         "balance_drop_usd": None})
    runs.sort(key=lambda r: r.get("started_utc", ""))
    active = [r for r in runs if r.get("reason") != "no_request"]
    matched = [r for r in active if r["status"] == "matched"]
    subtotal = sum((Decimal(str(r["balance_drop_usd"])) for r in matched), ZERO)
    measured = bool(active) and not legacy and not damaged and all(
        r["balance_drop_usd"] is not None for r in active)
    observed = (sum((Decimal(str(r["balance_drop_usd"])) for r in active), ZERO)
                if measured else None)
    complete = measured and len(active) == len(matched)
    return {"scope": "report_directory", "runs": runs, "legacy_rows": legacy,
            "invalid_directory_or_files": damaged, "complete": complete,
            "observed_net_decrease_usd": float(observed) if observed is not None else None,
            "matched_subtotal_usd": float(subtotal) if matched else None,
            "reconciled_usd": float(subtotal) if complete else None,
            "balance_alert": summarize_balance_alerts(
                collect_balance_observations(ledger),
                scope="report_directory",
                low_balance_usd=low_balance_usd,
            )}
