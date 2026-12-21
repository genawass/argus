import unittest

from export import build


class ExportTest(unittest.TestCase):
    def test_records_links_and_mapping(self):
        records = [
            dict(id=1, issue='TAM-1', entities=['tool/a'], claim='old', quote='proof',
                 status='superseded', supersedes=[], disputed_with=[]),
            dict(id=2, issue='TAM-2', entities=['tool/a'], claim='new', quote='evidence',
                 status='current', supersedes=[1], disputed_with=[3], verified_by=None),
            dict(id=3, issue='TAM-3', entities=['tool/a'], claim='other', quote='quote',
                 status='current', supersedes=[], disputed_with=[2]),
        ]
        base = {'directed': True, 'multigraph': False, 'graph': {},
                'nodes': [{'id': 'code', 'label': 'code'}], 'links': []}
        graph = build({'data': records}, base, {'tool/a': 'code'})
        finding = next(n for n in graph['nodes'] if n['id'] == 'tam:finding:2')
        self.assertEqual(finding['tam_finding'], records[1])
        self.assertIn('[current]', finding['label'])
        relations = [(e['source'], e['target'], e['relation']) for e in graph['links']]
        self.assertIn(('tam:finding:2', 'tam:finding:1', 'supersedes'), relations)
        self.assertIn(('tam:finding:2', 'tam:finding:3', 'disputed'), relations)
        self.assertEqual(sum(r[2] == 'disputed' for r in relations), 1)
        self.assertIn(('tam:entity:tool/a', 'code', 'mapped_to'), relations)
        self.assertEqual(len(base['nodes']), 1)

    def test_rejects_unknown_mapping_and_collisions(self):
        row = dict(id=1, issue='TAM-1', entities=['tool/a'], claim='x', quote='q',
                   status='current')
        with self.assertRaises(ValueError):
            build([row], mappings={'tool/a': 'missing'})
        base = {'nodes': [{'id': 'tam:finding:1'}], 'links': []}
        with self.assertRaises(ValueError):
            build([row], base)


if __name__ == '__main__':
    unittest.main()
