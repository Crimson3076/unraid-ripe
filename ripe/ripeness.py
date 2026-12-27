"""Evidence-driven update recommendations. This module never performs updates.

A full soak requires a quiet window: a release superseded before its deadline
never becomes ripe just by growing old. A release that already completed its
quiet window stays a viable older target. Every release retains its own clock.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import re
from typing import Any

from ripe.models import AppRecord, AppView, Release, Settings, utcnow
from ripe.versions import compare_versions, parse_version, semver_major_bump, version_parts

_TAG_ORDER = {"security": 0, "breaking": 1, "migration": 2, "deprecation": 3,
              "big_feature": 4, "bugfix": 5, "performance": 6, "docs_only": 7}
_STATUS_ORDER = {"recommended_now": 0, "read_first": 1, "unknown": 2,
                 "waiting": 3, "ripe": 4, "up_to_date": 5}
_TIER_ORDER = {"infrastructure": 0, "internet": 1, "general": 2}
_ADVISORY = re.compile(r"\b(?:CVE-\d{4}-\d{4,}|GHSA(?:-[23456789cfghjmpqrvwx]{4}){3})\b", re.I)
_URGENT_SEVERITY = ("high", "critical")
_DATABASE = re.compile(r"(?:^|[\W_])(?:mariadb|mysql|postgres(?:ql)?|redis|mongo(?:db)?)(?:$|[\W_])", re.I)

# Shown as badges, and checked by the "read first" rule below.
MAJOR_JUMP = "Big version jump"
DATABASE_JUMP = "Database version jump: may need a data upgrade"


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _classification(release: Release) -> dict[str, Any]:
    result = release.classification or {}
    return {} if result.get("status") == "unknown" else result


def _applicable(release: Release, kind: str, index: int) -> bool:
    """Only explicit locally evidenced exclusions suppress an item."""
    for item in release.applicability:
        if item.get("kind") == kind and item.get("index") == index:
            return not (item.get("status") == "does_not_apply"
                        and item.get("evidence") and item.get("profile_evidence"))
    return True


def _has_applicable(release: Release, kind: str) -> bool:
    return any(item.get("evidence") and _applicable(release, kind, i)
               for i, item in enumerate(_classification(release).get(kind, [])))


def advisory_ids(release: Release) -> list[str]:
    """Advisory IDs quoted by an applicable security item, so an advisory for an
    excluded fix cannot make a different fix urgent."""
    items = _classification(release).get("security", [])
    text = " ".join(f"{item.get('evidence') or ''} {item.get('description') or ''}"
                    for i, item in enumerate(items)
                    if item.get("evidence") and _applicable(release, "security", i))
    return sorted({m.upper() for m in _ADVISORY.findall(text)} & {m.upper() for m in _ADVISORY.findall(release.notes or "")})


_SEVERE_WORDS = re.compile(r"\bcritical\b|\bhigh[- ]severity\b|\bsevere\b|remote code|\bRCE\b|arbitrary code|unauthenticated|"
                           r"pre-?auth|auth(?:entication)?[- ]bypass|privilege escalation|CVSS[^0-9]{0,12}(?:[7-9](?:\.\d)?|10)", re.I)


def _severity(item: dict) -> str:
    """A model's high/critical is urgent only when the release line itself supports it; otherwise medium.
    (Seen live: a routine dependency bump labelled critical.) Advisory IDs are urgent on their own."""
    severity = str(item["severity"]).lower()
    if severity in _URGENT_SEVERITY and not _SEVERE_WORDS.search(f"{item.get('evidence') or ''}"):
        return "medium"
    return severity


def _security_severities(release: Release) -> list[str]:
    items = _classification(release).get("security", [])
    return sorted({_severity(item) for i, item in enumerate(items)
                   if item.get("evidence") and item.get("severity") and _applicable(release, "security", i)})


def _security_urgent(release: Release) -> bool:
    return bool(advisory_ids(release)) or any(s in _URGENT_SEVERITY for s in _security_severities(release))


def _security_ready_at(release: Release, settings: Settings) -> datetime | None:
    if not _has_applicable(release, "security") or release.published_at is None:
        return None
    published = _aware(release.published_at)
    return published if _security_urgent(release) else published + timedelta(days=settings.patch_soak_days)


def _security_ready(release: Release, settings: Settings, now: datetime) -> bool:
    """A security claim alone never skips the soak: only an advisory ID or high
    severity does. Otherwise the short patch soak still applies, so a hostile
    upstream cannot get an hours-old release recommended by writing "Security"."""
    if not _has_applicable(release, "security"):
        return False
    if _security_urgent(release):
        return True
    return release.published_at is not None and \
        _aware(release.published_at) + timedelta(days=settings.patch_soak_days) <= now


def _security_detail(releases: list[Release]) -> str:
    severities = sorted({s for r in releases for s in _security_severities(r)})
    ids = sorted({i for r in releases for i in advisory_ids(r)})
    # Unraid OS bundles hundreds of advisories; name a few and count the rest.
    shown = ", ".join(ids[:4]) + (f" and {len(ids) - 4} more advisories" if len(ids) > 4 else "")
    parts = ([f"severity {', '.join(severities)}"] if severities else []) + ([shown] if ids else [])
    return f" ({'; '.join(parts)})" if parts else ""


def _disagreed(release: Release) -> bool:
    # A disagreement needs two models that actually answered.
    return release.model_disagreement and len((release.classification or {}).get("provenance", [])) > 1


def _needs_review(releases: list[Release]) -> bool:
    return any(_disagreed(r) or (r.classification or {}).get("keyword_warnings")
               for r in releases)


def _review_reason(releases: list[Release]) -> str:
    """Name only what actually happened: two configured models disagreed, or keyword coverage is incomplete."""
    causes = []
    if any(_disagreed(r) for r in releases):
        causes.append("model disagreement")
    if any((r.classification or {}).get("keyword_warnings") for r in releases):
        causes.append("incomplete keyword coverage")
    return f"Review {' and '.join(causes) or 'flagged evidence'} before deciding."


def soak_deadline(release: Release, releases: list[Release], settings: Settings,
                  tier: str) -> datetime | None:
    """Calculate an individual clock without guessing missing publication dates."""
    if release.published_at is None:
        return None
    published = _aware(release.published_at)
    days = settings.soak_days.get(tier, 14)
    version = parse_version(release.version)
    if settings.patch_exception and version and not version.is_prerelease:
        parts = version.release
        if len(parts) >= 3 and parts[2] > 0:
            # A trustworthy first release is required; an earlier patch is not
            # evidence of the start of this major/minor line.
            bases = [r for r in releases if (p := parse_version(r.version))
                     and not p.is_prerelease and len(p.release) >= 3
                     and p.release[:2] == parts[:2] and p.release[2] == 0
                     and r.published_at is not None]
            if bases:
                base_date = min(_aware(r.published_at) for r in bases)
                base_mature = base_date + timedelta(days=days)
                # Patch exception only unlocks once the original line is old
                # enough, and the patch itself must complete its short soak.
                return min(published + timedelta(days=days),
                           max(base_mature, published + timedelta(days=settings.patch_soak_days)))
    return published + timedelta(days=days)


def _sort_releases(releases: list[Release]) -> list[Release]:
    return sorted(releases, key=lambda r: parse_version(r.version))


def _newer_dates(pending: list[Release]) -> dict[str, tuple[datetime | None, bool]]:
    """For each release: the earliest publish date among strictly newer pending releases, and whether any of
    them has no date. One pass from the newest version down instead of comparing every pair."""
    parsed = sorted(((v, r) for r in pending if (v := parse_version(r.version)) is not None), key=lambda item: item[0], reverse=True)
    result: dict[str, tuple[datetime | None, bool]] = {}
    earliest: datetime | None = None
    undated = False
    index = 0
    while index < len(parsed):
        version = parsed[index][0]
        same = []
        while index < len(parsed) and parsed[index][0] == version:
            same.append(parsed[index][1])
            index += 1
        for release in same:
            result[release.id] = (earliest, undated)
        for release in same:
            if release.published_at is None:
                undated = True
            else:
                date = _aware(release.published_at)
                earliest = date if earliest is None or date < earliest else earliest
    return result


def _is_ripe(release: Release, pending: list[Release], all_releases: list[Release],
             settings: Settings, tier: str, now: datetime,
             newer: dict[str, tuple[datetime | None, bool]] | None = None) -> bool:
    if release.prerelease or (v := parse_version(release.version)) is None or v.is_prerelease:
        return False
    deadline = soak_deadline(release, all_releases, settings, tier)
    if deadline is None or deadline > now:
        return False
    earliest, undated = (newer if newer is not None else _newer_dates(pending)).get(release.id, (None, False))
    # An unknown release date cannot establish a quiet interval.
    if undated:
        return False
    return earliest is None or earliest >= deadline


ESTIMATE_TOLERANCE = timedelta(hours=12)


def _image_tag(app: AppRecord) -> str | None:
    name = (app.image or '').rsplit('/', 1)[-1]
    return name.split(':', 1)[1].split('@', 1)[0] if ':' in name else None


def estimate_installed(app: AppRecord, releases: list[Release]) -> str | None:
    """For an image on a rolling tag (:latest, :main) or a floating one (:1, :16, :7-alpine): the newest stable
    release published by the time the image was built (plus a little slack, since release images are usually
    built shortly after the release is published). A floating tag only matches releases in its own line."""
    if app.latest_only or app.image_created_at is None or app.detected.get("local_build"):
        return None
    prefix: tuple[int, ...] = ()
    if parse_version(app.installed_version) is not None:
        parts = version_parts(app.installed_version)
        tag = _image_tag(app)
        # Only a short version that *is* the image tag floats; HA and Unraid versions are exact.
        if app.source != "docker" or not parts or len(parts) >= 3 or tag is None or version_parts(tag) != parts:
            return None
        if not any((p := version_parts(r.version)) and len(p) > len(parts) and p[:len(parts)] == parts for r in releases):
            return None
        prefix = parts
    cutoff = _aware(app.image_created_at) + ESTIMATE_TOLERANCE
    out = [r for r in releases if (v := parse_version(r.version)) is not None and not v.is_prerelease
           and not r.prerelease and r.published_at is not None and _aware(r.published_at) <= cutoff
           and (version_parts(r.version) or ())[:len(prefix)] == prefix]
    return max(out, key=lambda r: parse_version(r.version)).version if out else None


def build_view(app: AppRecord, releases: list[Release], settings: Settings,
               now: datetime | None = None) -> AppView:
    estimate = estimate_installed(app, releases)
    if estimate:
        view = _build_view(app.model_copy(update={"installed_version": estimate}), releases, settings, now)
        view.app, view.installed_estimate = app, estimate
        tag = _image_tag(app) or 'latest'
        built = _aware(app.image_created_at).date().isoformat()
        kind = "floating" if parse_version(app.installed_version) is not None else "rolling"
        note = f"Installed version estimated as {estimate} from the image date ({built}, {kind} :{tag} tag)."
        view.reason = f"{note} {view.reason}".strip()
    else:
        view = _build_view(app, releases, settings, now)
    if not app.error:
        status = str(app.detected.get("registry_status") or "")
        if view.status == "unknown" and status.startswith("Private image"):
            view.reason = status
        return view
    # Keep proven risk cautions visible, but stale inventory cannot establish
    # that an app is current or that its newest update has completed a soak.
    if view.status not in ("recommended_now", "read_first"):
        view.status, view.status_label = "unknown", "Unknown"
        view.recommended_version = None
        view.reason = "This source could not be reached. Showing the last known data."
        if app.detected.get("invalid_mapping"):
            view.reason = "Mapping needs attention: the upstream repository was not found. Choose a repository in the app profile."
    else:
        view.reason = "Source unavailable; last known data shown. " + view.reason
    view.days_remaining = None
    view.next_ripe_at = None
    return view


def _build_view(app: AppRecord, releases: list[Release], settings: Settings,
                now: datetime | None = None) -> AppView:
    now = _aware(now or utcnow())
    valid = [r for r in releases if parse_version(r.version) is not None]
    ordered = _sort_releases(valid)
    latest = app.latest_version
    # HA's reported latest (and an explicitly selected release channel) is
    # authoritative. A GitHub beta above that ceiling is not a pending update.
    # Without a declared latest, the default channel is stable only.
    if not latest:
        stable = [r for r in ordered if not r.prerelease and not parse_version(r.version).is_prerelease]
        latest = stable[-1].version if stable else None
    selected_latest = parse_version(latest)
    prerelease_channel = bool(app.latest_version and selected_latest and selected_latest.is_prerelease)
    pending = [r for r in ordered
               if compare_versions(r.version, app.installed_version) == 1
               and (ceiling := compare_versions(r.version, latest)) is not None and ceiling <= 0
               and (prerelease_channel or not (r.prerelease or parse_version(r.version).is_prerelease))]
    history = [r for r in ordered if (c := compare_versions(r.version, app.installed_version)) is not None and c <= 0]
    available_notes = [r for r in releases
                       if compare_versions(r.version, app.installed_version) is None
                       and (compare_versions(r.version, latest) in (None, -1, 0))]
    # A card-level tag must hold for the whole pending span, not for one release in it.
    tag_sets = [set(_classification(r).get("tags", [])) for r in pending]
    tags = sorted(set.intersection(*tag_sets) if tag_sets else set(),
                  key=lambda tag: (_TAG_ORDER.get(tag, 99), tag))
    signals: list[str] = []
    if app.latest_only:
        signals.append("Only :latest is available; choose latest or wait")
    if any(r.prerelease or (parse_version(r.version) and parse_version(r.version).is_prerelease) for r in pending):
        signals.append("Pending span includes a pre-release")
    if semver_major_bump(app.installed_version, latest):
        signals.append(MAJOR_JUMP)
        if _DATABASE.search(f"{app.name} {app.image or ''}"):
            signals.append(DATABASE_JUMP)
    newest_known, installed_parts = version_parts(ordered[-1].version) if ordered else None, version_parts(app.installed_version)
    if (app.upstream_repo and newest_known and installed_parts and newest_known[0] < installed_parts[0]
            and installed_parts[0] < 1900 and newest_known[0] < 1900):
        signals.append(f"Probably the wrong repository: its newest release ({ordered[-1].version}) is much older than the installed {app.installed_version}")
    view = AppView(app=app, status="unknown", status_label="Unknown", latest_version=latest,
                   pending=pending, history=history, available_notes=available_notes,
                   no_notes=[r.version for r in pending if not r.notes.strip()], releases_behind=len(pending), tags=tags,
                   hard_signals=signals, reason="Could not determine an installed version or release notes.")
    if app.detected.get("local_build"):
        view.status_label, view.reason = "Local build (not tracked)", "Built locally, never pulled from a registry. Map it to a GitHub repository to track its releases."
    if app.latest_only:
        return _latest_only_view(view, settings, now)
    if parse_version(app.installed_version) is None:
        return view
    comparison = compare_versions(latest, app.installed_version)
    if comparison is not None and comparison <= 0:
        return view.model_copy(update={"status": "up_to_date", "status_label": "Up to date",
                                       "reason": "No newer version is known."})
    if comparison is None and not pending:
        return view
    if not pending:
        return view.model_copy(update={"reason": "A newer version is reported, but its release notes or publication date are unavailable."})
    newest = pending[-1]
    latest_missing = compare_versions(latest, newest.version) == 1
    deadline = None if latest_missing else soak_deadline(newest, releases, settings, app.profile.tier)
    days_left = max(0, math.ceil((deadline - now).total_seconds() / 86400)) if deadline else None
    security_at = None
    if not latest_missing and not any(_security_ready(r, settings, now) for r in pending):
        times = [t for r in pending if (t := _security_ready_at(r, settings))]
        security_at = min(times, default=None)
        if security_at and (deadline is None or security_at < deadline):
            deadline = security_at
            days_left = max(0, math.ceil((deadline - now).total_seconds() / 86400))
        else:
            security_at = None
    newer = _newer_dates(pending)
    ripe = [] if latest_missing else [r for r in pending if _is_ripe(r, pending, releases, settings, app.profile.tier, now, newer)]
    target = ripe[-1] if ripe else None
    security = [r for r in pending if _security_ready(r, settings, now)]
    # The earliest version containing all known fixes is the last fixing
    # release. Recommending the first would knowingly omit later security fixes,
    # so unsoaked applicable fixes still constrain the target once one is ready.
    last_fix = [r for r in pending if _has_applicable(r, "security")][-1:] if security else []
    if last_fix and (target is None or compare_versions(target.version, last_fix[0].version) == -1):
        target = last_fix[0]
    view.recommended_version = target.version if target else None
    # Releases that normalise equal (V1.07 vs v1.7.0) display with the latest's spelling.
    if target and latest and compare_versions(target.version, latest) == 0:
        view.recommended_version = latest
    view.next_ripe_at = deadline
    view.days_remaining = days_left
    applicable_break = any(_has_applicable(r, kind) for r in pending for kind in ("breaking", "migration"))
    attention = _needs_review(pending)
    unknown = latest_missing or any(not r.notes.strip() or not _classification(r) for r in pending)
    if security:
        view.status, view.status_label = "recommended_now", "Recommended now"
        view.reason = f"Fixes a security problem that affects you{_security_detail(security)}. {target.version if target else last_fix[0].version} is the first version with every known fix. Nothing is installed until you do it."
        if applicable_break:
            view.reason += " Read the applicable breaking or migration steps first."
    elif applicable_break or attention or any(s in signals for s in (MAJOR_JUMP, DATABASE_JUMP, "Pending span includes a pre-release")):
        view.status, view.status_label = "read_first", "Read first"
        view.reason = "Ready, but something may need your attention first. Read the steps below before updating." if applicable_break or signals else ""
    elif unknown:
        queued = any(r.notes.strip() and r.classification is None for r in pending)
        if queued and not latest_missing:
            view.status_label = "Analysis pending"
        view.reason = ("Latest version has no release record or date; no safety conclusion can be made." if latest_missing else
                       "Analysis pending: release notes are queued for the local model." if queued else
                       "Release classification or changelog is unavailable; no safety conclusion can be made.")
    elif target:
        view.status, view.status_label = "ripe", "Ripe"
        view.reason = f"{target.version} has been out long enough, with no newer release replacing it."
        if target.version != newest.version and days_left is not None:
            view.reason += f" Newest {newest.version} still needs {days_left} days."
    elif deadline is not None:
        view.status, view.status_label = "waiting", "Waiting"
        view.reason = (f"An applicable security fix becomes recommended in {days_left} days." if security_at
                       else f"Newest {newest.version} needs {days_left} more days.")
        if any((d := soak_deadline(r, releases, settings, app.profile.tier)) and d <= now for r in pending[:-1]):
            view.reason += " Earlier releases were superseded before completing their soak; the clock restarted."
    else:
        view.reason = "The release date is unknown, so Ripe cannot count down the waiting time."
    if attention:
        view.reason = (view.reason + " " + _review_reason(pending)).strip()
    return view


def _latest_only_view(view: AppView, settings: Settings, now: datetime) -> AppView:
    app = view.app
    ready = [r for r in view.pending if _security_ready(r, settings, now)]
    security = bool(ready)
    breaking = any(_has_applicable(r, kind) for r in view.pending for kind in ("breaking", "migration"))
    attention = _needs_review(view.pending)
    digest_matches = bool(app.installed_digest and app.latest_digest and app.installed_digest == app.latest_digest)
    if digest_matches or app.update_available is False:
        if security or breaking or attention or any(_has_applicable(r, "security") for r in view.pending):
            view.status, view.status_label = "read_first", "Read first"
            view.reason = "Latest image digest is already installed, but pending upstream notes need review. Verify whether this image contains the applicable changes."
            if attention:
                view.reason += " " + _review_reason(view.pending)
            return view
        return view.model_copy(update={"status": "up_to_date", "status_label": "Up to date", "reason": "Installed digest matches latest." if digest_matches else "Registry reports no image change."})
    changed = app.update_available is True or bool(app.installed_digest and app.latest_digest and app.installed_digest != app.latest_digest)
    if not changed:
        view.reason = "Only :latest is available and the remote digest could not be compared."
    elif app.image_changed_at is None:
        view.reason = "Image differs, but the date of the remote change is unknown; wait or inspect latest."
    else:
        deadline = _aware(app.image_changed_at) + timedelta(days=settings.soak_days.get(app.profile.tier, 14))
        view.days_remaining = max(0, math.ceil((deadline - now).total_seconds() / 86400))
        view.next_ripe_at = deadline
        view.status, view.status_label = ("ripe", "Ripe") if deadline <= now else ("waiting", "Waiting")
        view.recommended_version = "latest" if deadline <= now else None
        view.reason = f"Image changed on {_aware(app.image_changed_at).date().isoformat()}; only latest or wait is possible."
    if security:
        view.status, view.status_label = "recommended_now", "Recommended now"
        view.recommended_version = "latest"
        view.reason += f" Security fix that affects you{_security_detail(ready)} in the pending changelog: review latest now; a version-specific image target is unavailable. Your approval is still required."
        if breaking:
            view.reason += " Read the applicable breaking or migration steps first."
    elif breaking or attention:
        view.status, view.status_label = "read_first", "Read first"
        if breaking:
            view.reason += " Review the applicable breaking/migration items before deciding."
    if attention:
        view.reason += " " + _review_reason(view.pending)
    return view


def dashboard_sort_key(view: AppView) -> tuple[int, int, str]:
    return (_TIER_ORDER.get(view.app.profile.tier, 3), _STATUS_ORDER.get(view.status, 99), view.app.name.casefold())
