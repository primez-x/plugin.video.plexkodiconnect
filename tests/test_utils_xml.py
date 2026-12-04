"""utils.etree parses untrusted XML, refusing DTD and entity declarations"""
import importlib
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_utils_settings import load_utils


TESTS = Path(__file__).resolve().parent

ACCEPTED = {
    'utf-16': '<?xml version="1.0" encoding="UTF-16"?>'
              '<MediaContainer size="1"><Video title="é"/></MediaContainer>'
              .encode('utf-16'),
    'utf-16 without declaration': '<MediaContainer size="1">'
                                  '<Video title="é"/></MediaContainer>'
                                  .encode('utf-16'),
    'comment': b'<MediaContainer size="1"><!-- <!DOCTYPE x> <!ENTITY a "b">'
               b' --><Video title="a"/></MediaContainer>',
    'cdata': b'<MediaContainer size="1"><Video title="a"><Summary>'
             b'<![CDATA[<!DOCTYPE x [<!ENTITY a "b">]>]]></Summary></Video>'
             b'</MediaContainer>',
    'attribute': b'<MediaContainer size="1"><Video title="&lt;!DOCTYPE x&gt;"'
                 b' summary="&lt;!ENTITY"/></MediaContainer>',
}

REJECTED = {
    'internal subset': b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol '
                       b'"lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
                       b'<lolz>&lol2;</lolz>',
    'external entity': b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY xxe '
                       b'SYSTEM "file:///etc/passwd">]><x>&xxe;</x>',
    'external dtd': b'<?xml version="1.0"?><!DOCTYPE x SYSTEM '
                    b'"http://example.invalid/x.dtd"><x/>',
    'bare doctype': b'<!DOCTYPE x><x/>',
    'utf-16 doctype': '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'
                      .encode('utf-16'),
    'str': '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>',
    'undefined entity': b'<x>&a;</x>',
}


class XmlParsingTests(unittest.TestCase):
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
            for name, value in saved.items():
                setattr(package, name, value)
        self.addCleanup(restore)
        self.utils = load_utils()

    def test_xml_without_dtd_is_parsed(self):
        for name, data in ACCEPTED.items():
            with self.subTest(name):
                xml = self.utils.etree.fromstring(data)
                self.assertEqual(xml.tag, 'MediaContainer')
                self.assertEqual(len(xml), 1)
                tree = self.utils.etree.parse(io.BytesIO(data))
                self.assertEqual(tree.getroot()[0].tag, 'Video')
        self.assertEqual(
            self.utils.etree.fromstring(ACCEPTED['utf-16'])[0].get('title'),
            'é')

    def test_dtd_and_entities_are_rejected(self):
        for name, data in REJECTED.items():
            with self.subTest(name):
                with self.assertRaises(self.utils.ParseError):
                    self.utils.etree.fromstring(data)
                if isinstance(data, bytes):
                    with self.assertRaises(self.utils.ParseError):
                        self.utils.etree.parse(io.BytesIO(data))

    def test_python_xml_parser_rejects_dtd_too(self):
        # Without the C accelerator of xml.etree.ElementTree
        script = '\n'.join((
            'import sys',
            'sys.modules["_elementtree"] = None',
            'sys.path.insert(0, %r)' % str(TESTS),
            'from test_utils_xml import ACCEPTED, REJECTED',
            'from test_utils_settings import load_utils',
            'utils = load_utils()',
            'assert hasattr(utils.undefused_etree.XMLParser(), "parser")',
            'for data in ACCEPTED.values():',
            '    assert utils.etree.fromstring(data).tag == "MediaContainer"',
            'for name, data in REJECTED.items():',
            '    try:',
            '        utils.etree.fromstring(data)',
            '    except utils.ParseError:',
            '        continue',
            '    sys.exit("Accepted " + name)',
        ))
        result = subprocess.run([sys.executable, '-c', script],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
