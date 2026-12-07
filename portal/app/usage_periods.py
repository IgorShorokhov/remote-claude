import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WINDOWS = (('5h', 'five_hour', 5 * 3600), ('Weekly', 'seven_day', 7 * 86400), ('Monthly', 'seven_day_mt', 30 * 86400))
LENGTH = {label: length for label, _, length in WINDOWS}
MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.lower().split()
CLI_TIME = re.compile(r'(?:(\w{3}) (\d{1,2}),\s*)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s+\(([^()]+)\)', re.I)


def _cli_reset(text, label, observed_at):
    m = CLI_TIME.fullmatch(text.strip()) if isinstance(text, str) else None
    if not m or label not in LENGTH:
        return None
    month, day, hour, minute, suffix, zone = m.groups()
    if not month and label != '5h':
        return None
    try:
        tz = ZoneInfo(zone)
        local = datetime.fromtimestamp(observed_at, tz)
        hour, minute = int(hour), int(minute or 0)
        if suffix:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if suffix.lower() == 'pm' else 0)
        if month:
            month = MONTHS.index(month.lower()) + 1
            year = local.year + ((month, int(day)) < (local.month, local.day))
            times = [datetime(year, month, int(day), hour, minute)]
        else:
            today = datetime(local.year, local.month, local.day, hour, minute)
            times = [today, today + timedelta(days=1)]
        candidates = set()
        for wall in times:
            for fold in (0, 1):
                stamp = int(wall.replace(tzinfo=tz, fold=fold).timestamp())
                if observed_at < stamp <= observed_at + LENGTH[label] and datetime.fromtimestamp(stamp, tz).replace(tzinfo=None) == wall:
                    candidates.add(stamp)
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        return None
    return candidates.pop() if len(candidates) == 1 else None


def with_resets(rows, observed_at, previous=()):
    prior = {r['label']: r.get('resets_at') for r in previous}
    out = []
    for original in rows:
        row = dict(original)
        label = row['label']
        if not row.get('resets_at') and not row.get('expired'):
            end = _cli_reset(row.get('resets'), label, observed_at)
            old = prior.get(label)
            if old and observed_at < old <= observed_at + LENGTH.get(label, 0) and (end is None or end // 60 == old // 60):
                end = old
            if end is not None:
                row['resets_at'] = end
        out.append(row)
    return out
