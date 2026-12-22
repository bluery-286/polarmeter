"""The Korea intraday stale guard is off on exchange holidays. No network."""
from datetime import datetime, timezone

import polarmeter_cache_snapshot as cache


def main():
    def active(day, hour=3, minute=0):
        return cache.is_kr_intraday_guard_active(datetime(*day, hour, minute, tzinfo=timezone.utc))
    assert active((2026, 12, 24)) and active((2026, 12, 28)) and active((2026, 12, 30))
    assert not active((2026, 12, 25)) and not active((2026, 12, 31)) and not active((2027, 1, 1))
    assert not active((2026, 12, 26)), 'weekend'
    # 09:30 to 16:40 KST, both ends included
    assert active((2026, 12, 24), 0, 30) and not active((2026, 12, 24), 0, 29)
    assert active((2026, 12, 24), 7, 40) and not active((2026, 12, 24), 7, 41)
    print('PASS KR holiday guard: 12-25, 12-31, 1-1 and weekends closed; trading days unchanged')


if __name__ == '__main__':
    main()
