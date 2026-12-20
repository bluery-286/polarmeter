"""Offline regression for verified optional display metadata and previous-link retention."""
from datetime import datetime, timezone
from verified_releases import title_metadata, retain_on_timeout


def main():
    title = 'U.S. International Transactions and Investment Position, 3rd Quarter 2026'
    assert title_metadata('BEA', title, 'accounts') == {'title': title, 'priority': 'context', 'topicDetail': 'accounts'}
    assert title_metadata('BEA', 'GDP, 3rd Quarter 2026', 'growth')['priority'] == 'major'
    assert title_metadata('BEA', 'GDP by County, 2025', 'growth') == {}
    assert title_metadata('한국은행', '공식 제목', 'macro') == {}
    assert title_metadata('MOTIR', '반도체 산업', 'chips') == {}
    assert title_metadata('EIA', '<untrusted>', 'fuel') == {}
    assert title_metadata('MODS', '고용동향', 'jobs') == {'title': '고용동향', 'priority': 'major'}
    old = {'url':'https://mods.go.kr/board.es?mid=a10301010000&act=view&bid=12&list_no=345',
           'topic':'jobs', 'releaseDate':'2026-12-19', 'title':'고용동향', 'priority':'major'}
    baseline = {'supplement': {'MODS': {'status':'verified','collectedAt':'2026-12-19T08:00:00+00:00','items':[old]}, 'MOTIR':{'status':'empty','items':[]}}}
    audit = {'MODS': {'feedTimeout':True}, 'MOTIR':{}}
    def failed():
        return {'supplement': {'MODS': {'status':'failed','items':[]},'MOTIR':{'status':'empty','items':[]}}}
    now = datetime(2026,12,20,8,tzinfo=timezone.utc)
    links = failed()
    assert retain_on_timeout(baseline,links,audit,now) == {'MODS'}
    assert links['supplement']['MODS']['previous']['items'] == [old]
    links = failed()
    escaped = title_metadata('MODS', '고용 &amp;amp; 동향', 'jobs')
    assert escaped['title'] == '고용 &amp; 동향'
    old.update(escaped)
    links = failed()
    assert retain_on_timeout(baseline,links,audit,now) == {'MODS'}
    assert links['supplement']['MODS']['previous']['items'] == [old]
    old['priority'] = 'context'
    links = failed()
    assert not retain_on_timeout(baseline,links,audit,now)
    assert 'previous' not in links['supplement']['MODS']
    print('PASS verified title metadata, source scope, importance and timeout retention')

if __name__=='__main__':
    main()
