"""Exact seven-day windows from the clients' reported quota resets."""
import datetime as dt


CODEX = "Codex"
GEMINI = "Gemini"
THIRD_PARTY = "Claude 和 GPT"
ALL_MODELS = "Antigravity"
WEEK_SECONDS = 7 * 24 * 60 * 60
_GROUPS = {"gemini": GEMINI, "gemini models": GEMINI, "3p": THIRD_PARTY,
           "claude and gpt": THIRD_PARTY, "claude and gpt models": THIRD_PARTY,
           "all models": ALL_MODELS, "all": ALL_MODELS}


def _group(row):
    key = row["id"]
    if row["provider"] == "codex":
        return CODEX if key in ("codex/primary", "codex/secondary") else None
    parts = key.split("/")
    if row["provider"] != "antigravity" or len(parts) != 3 or parts[0] != "quota":
        return None
    # CLI group IDs can be opaque. Its display label also carries the group name.
    for value in (parts[1], row["label"].partition(" · ")[0]):
        name = " ".join(value.lower().replace("_", " ").replace("-", " ").split())
        if name in _GROUPS:
            return _GROUPS[name]
    return None


def _bounds(row, midnight):
    if row is None or row["reset_at"] is None:
        return None
    reset = row["reset_at"]
    # Reports can round the reset and observation timestamps independently.
    if not midnight <= reset <= row["ts"] + WEEK_SECONDS + 1:
        return None
    return reset - WEEK_SECONDS, reset


def resolve(quotas, provider, now):
    today = dt.date.fromtimestamp(now)
    start_today = dt.datetime.combine(today, dt.time()).timestamp()
    end_today = dt.datetime.combine(today + dt.timedelta(days=1), dt.time()).timestamp()
    latest, confirmed_today = {}, {}
    for row in quotas:
        if (provider != "all" and row["provider"] != provider) or row["ts"] > now:
            continue
        key = (row["provider"], row["id"])
        if key not in latest or row["ts"] > latest[key]["ts"]:
            latest[key] = row
        # Some clients clear the countdown on reset. Keep today's last
        # known boundary for this bucket until another reset is reported.
        reset = row["reset_at"]
        if row["window_minutes"] == 10080 and reset is not None and start_today <= reset < end_today:
            previous = confirmed_today.get(key)
            if (previous is None or row["ts"] > previous["ts"]) and _bounds(row, start_today):
                confirmed_today[key] = row

    recognized, windows = set(), {}
    for key, row in latest.items():
        group = _group(row)
        if group is None:
            continue
        recognized.add(group)
        if row["window_minutes"] != 10080:
            continue
        schedule = row if row["reset_at"] is not None else confirmed_today.get(key)
        bounds = _bounds(schedule, start_today)
        # Primary and secondary can swap roles. Choose the newest observed
        # usable weekly slot, independent of the short-window slot's name.
        if group == CODEX and bounds is None:
            continue
        # A new CLI group report can explicitly clear its next reset. An
        # earlier date recorded under a retired bucket ID must not revive it.
        if group not in windows or row["ts"] > windows[group][0]:
            windows[group] = (row["ts"], bounds)

    groups = []
    if provider in ("all", "codex"):
        groups.append(("codex", CODEX))
    if provider in ("all", "antigravity"):
        families = [g for g in (GEMINI, THIRD_PARTY) if g in recognized]
        if (ALL_MODELS in windows and windows[ALL_MODELS][1]) or not families:
            families = [ALL_MODELS]
        groups.extend(("antigravity", group) for group in families)
    cycles = []
    for source, group in groups:
        bounds = windows[group][1] if group in windows else None
        start, end = bounds or (None, None)
        cycles.append(dict(provider=source, group=group, start=start, end=end))
    return cycles


# The transcript stores raw model IDs. Match family names at the start, also
# allowing the vendor-qualified and MODEL_* spellings used by the clients.
_MODEL_PREFIXES = {
    GEMINI: ("gemini", "models/gemini", "google/gemini", "model/gemini", "model/google/gemini"),
    THIRD_PARTY: ("claude", "anthropic/claude", "model/claude", "model/anthropic/claude",
                  "gpt", "openai/gpt", "model/gpt", "model/openai/gpt"),
}


def model_predicate(group):
    """Use the same client model spellings for a history range and a quota week."""
    prefixes = _MODEL_PREFIXES.get(group, ())
    match = "(lower(trim(model)) || '-') GLOB ?"
    args = [prefix.replace("/", "[-_/ ]") + "[-_/ .0-9]*" for prefix in prefixes]
    return ("(" + " OR ".join(match for _ in args) + ")" if args else ""), args


def predicate(cycles):
    parts, args = [], []
    for cycle in cycles:
        if cycle["start"] is None:
            continue
        part = "provider=? AND ts>=? AND ts<?"
        args.extend((cycle["provider"], cycle["start"], cycle["end"]))
        models, values = model_predicate(cycle["group"])
        if models:
            part += " AND " + models
            args.extend(values)
        parts.append("(" + part + ")")
    return "(" + (" OR ".join(parts) or "0") + ")", args
