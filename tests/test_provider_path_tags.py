"""Provider IDs may stay in metadata without being repeated in filesystem names."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import discs
TMP = discs.setup_env({})
import identify
import naming


class ProviderPathTags(unittest.TestCase):
    def test_server_styles_and_opt_out(self):
        for server, expected in [('plex','{tmdb-46260}'),('jellyfin','[tmdbid-46260]'),('emby','[tmdbid=46260]'),('kodi','')]:
            cfg = {'media_server':server}
            self.assertEqual(naming.id_tag(cfg, '46260'), expected)
            cfg['provider_ids_in_names'] = False
            self.assertEqual(naming.id_tag(cfg, '46260'), '')
            self.assertFalse(naming.page_info(cfg)['provider_ids_in_names'])

    def entry(self, folder, tid='', fmt=''):
        return dict(folder_name=folder,title='Naruto',year='2002',id=tid,id_src='tmdb' if tid else '',format_folder=fmt)

    def test_reuse_both_tagged_and_plain_folders(self):
        for existing in ['Naruto (2002)', 'Naruto (2002) [tmdbid-46260]']:
            warnings = []
            result = identify.reuse_library_folder('shows\\Naruto (2002)', 'Naruto', '2002', '46260',
                       [self.entry(existing, '46260')], {'media_server':'jellyfin'}, warnings)
            self.assertEqual(result, 'shows\\' + existing)
            self.assertEqual(warnings, [])
        result = identify.reuse_library_folder('shows\\Naruto (2002) [tmdbid-46260]', 'Naruto', '2002', '46260',
                   [self.entry('Naruto (2002)')], {}, [])
        self.assertEqual(result, 'shows\\Naruto (2002)')

    def test_conflicting_id_gets_distinct_path(self):
        warnings = []
        result = identify.reuse_library_folder('shows\\Naruto (2002)', 'Naruto', '2002', '46260',
                   [self.entry('Naruto (2002)', '999')], {'media_server':'jellyfin','provider_ids_in_names':False}, warnings)
        self.assertEqual(result, 'shows\\Naruto (2002) [tmdbid-46260]')
        self.assertTrue(warnings)

    def test_other_format_does_not_change_destination(self):
        result = identify.reuse_library_folder('shows\\DVD\\Naruto (2002)', 'Naruto', '2002', '46260',
                   [self.entry('Existing Name', '46260', 'Blu-Ray')], {'format_folders':True}, [])
        self.assertEqual(result, 'shows\\DVD\\Naruto (2002)')

    def test_index_reads_nfo_id_without_renaming(self):
        root = TMP / 'nfo-library'
        show = root / 'shows' / 'Naruto (2002)'
        show.mkdir(parents=True)
        (show / 'tvshow.nfo').write_text('<tvshow><uniqueid type="tmdb">46260</uniqueid></tvshow>')
        cfg = dict(identify.DEFAULTS, plex_library_root=str(root), tv_folder='shows')
        item = identify.index_library(root, cfg)['shows'][0]
        self.assertEqual((item['id_src'],item['id']), ('tmdb','46260'))
        self.assertEqual(item['folder_name'], 'Naruto (2002)')
        self.assertTrue(show.exists())
        (show / 'tvshow.nfo').write_text('<broken')
        self.assertEqual(identify.nfo_tmdb_id(show / 'tvshow.nfo'), '')


if __name__ == '__main__':
    unittest.main()
