from china_stock_sim.market.disclosure_collect import DisclosureCollector


def test_collect_excludes_out_of_period_guidance_only_with_matching_document(tmp_path, monkeypatch):
    def notice(identity, title, category='FORECAST', published='2026-07-11'):
        return {'id': identity, 'payload': {'document_id': identity, 'title': title,
                                            'category': category, 'published_at': published}}

    collector = DisclosureCollector(tmp_path)
    collector._reset_run()
    current = notice('current', '2026年第三季度报告（更正后）', 'CORRECTION', '2026-12-04')
    prior = notice('prior', '2025年度业绩预告')
    stale = notice('stale', '2026年半年度业绩预告')
    proved = notice('proved', '2026年半年度业绩预告')
    same_period = notice('same', '2026年第三季度业绩预告')
    later = notice('later', '2026年第三季度业绩预告', published='2026-12-05')
    known = {
        row['id']: {'payload': {'catalog_observation_id': catalog, 'period_end': end}}
        for row, catalog, end in [(stale, 'old', '2026-06-30'), (proved, 'proved', '2026-06-30'),
                                  (same_period, 'same', '2026-09-30')]
    }
    selected = []
    monkeypatch.setattr(collector, '_body', lambda row, cache: selected.append(row['id']))
    collector._comparables('SZ002714', current, [current, prior, stale, proved, same_period, later], known)
    assert selected == ['prior', 'stale', 'same']
