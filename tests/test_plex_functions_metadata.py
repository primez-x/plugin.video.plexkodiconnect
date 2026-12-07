import importlib
import sys
import types
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def load_plex_functions(requests):
    """plex_functions whose PMS requests are appended to requests"""
    class DownloadUtils(object):
        def downloadUrl(self, url, **kwargs):
            requests.append(url)
            return ET.fromstring(
                '<MediaContainer><Video ratingKey="1"/></MediaContainer>')

    def extend_url(url, params):
        return '%s?%s' % (url, urllib.parse.urlencode(params))

    stubs = {
        'resources.lib.downloadutils': {
            'DownloadUtils': DownloadUtils,
            'exceptions': SimpleNamespace(RequestException=OSError)},
        'resources.lib.backgroundthread': {'Task': object},
        'resources.lib.utils': {'settings': lambda key: '200',
                                'extend_url': extend_url},
        'resources.lib.plex_tv': {},
        'resources.lib.variables': {},
        'resources.lib.app': {},
    }
    for name, attributes in stubs.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        sys.modules[name] = module
    sys.modules.pop('resources.lib.plex_functions', None)
    return importlib.import_module('resources.lib.plex_functions')


class GetPlexMetadataTests(unittest.TestCase):
    def setUp(self):
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        package = importlib.import_module('resources.lib')
        saved = dict(vars(package))

        def restore():
            for name in list(vars(package)):
                if name not in saved:
                    delattr(package, name)
            vars(package).update(saved)
        self.addCleanup(restore)
        self.requests = []
        self.PF = load_plex_functions(self.requests)

    def query(self):
        return dict(urllib.parse.parse_qsl(
            urllib.parse.urlsplit(self.requests[-1]).query))

    def test_item_metadata_comes_without_reviews(self):
        # Nothing reads PMS reviews from this metadata: the PMS must not
        # look them up and send them
        self.PF.GetPlexMetadata(16391)

        query = self.query()
        self.assertEqual(query['includeReviews'], '0')
        # Trailers and skip markers are still needed
        self.assertEqual(query['includeExtras'], '1')
        self.assertEqual(query['includeMarkers'], '1')


if __name__ == '__main__':
    unittest.main()
