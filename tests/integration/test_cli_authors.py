# This file is part of CycloneDX Python
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) OWASP Foundation. All Rights Reserved.


from io import BytesIO
from json import loads
from os.path import join
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from xml.etree.ElementTree import fromstring  # nosec B405

from tests import INFILES_DIRECTORY
from tests.integration import run_cli


class TestComponentAuthors(TestCase):

    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / 'pyproject.toml'
        self.project.write_text(
            '[project]\nname = "sample"\nversion = "1"\n'
            'authors = [{ name = "Ana", email = "ana@example.org" }, '
            '{ name = "Béa" }, { email = "dev@example.org" }]\n'
            'maintainers = [{ name = "Maintainer" }]\n', encoding='utf8')

    def _run(self, *args: str) -> str:
        res, out, err = run_cli(*args, '--output-reproducible', '-o=-', inp=BytesIO(b''))
        self.assertEqual(0, res, err)
        return out

    def test_pep621_root(self) -> None:
        for args in (('requirements', '-'), ('pipenv', join(INFILES_DIRECTORY, 'pipenv', 'no-deps'))):
            with self.subTest(args=args):
                result = self._run(*args, '--pyproject', str(self.project), '--gather-authors', '--sv', '1.6')
                root = loads(result)['metadata']['component']
                self.assertCountEqual(root['authors'], [
                    {'name': 'Ana', 'email': 'ana@example.org'}, {'name': 'Béa'}, {'email': 'dev@example.org'}])
                self.assertNotIn('author', root)

    def test_legacy_author(self) -> None:
        result = self._run('requirements', '-', '--pyproject', str(self.project), '--gather-authors', '--sv', '1.5')
        root = loads(result)['metadata']['component']
        self.assertEqual('Ana & Béa & dev@example.org', root.get('author'))
        self.assertNotIn('authors', root)

    def test_poetry_xml(self) -> None:
        self.project.write_text(
            '[tool.poetry]\nname = "sample"\nversion = "1"\n'
            'authors = ["Team (EU) <team@example.org>"]\n[tool.poetry.dependencies]\ndep = "1"\n',
            encoding='utf8')
        (self.root / 'poetry.lock').write_text(
            '[[package]]\nname = "dep"\nversion = "1"\n[metadata]\nlock-version = "2.0"\n', encoding='utf8')
        result = self._run('poetry', str(self.root), '--gather-authors', '--sv', '1.7', '--of', 'XML')
        # Only parse the local CLI's output for this synthetic manifest.
        bom = fromstring(result)  # nosec B314
        authors = bom.findall('{*}metadata/{*}component/{*}authors/{*}author')
        self.assertEqual([(a.findtext('{*}name'), a.findtext('{*}email')) for a in authors],
                         [('Team (EU)', 'team@example.org')])
        self.assertEqual('dep', bom.findtext('{*}components/{*}component/{*}name'))
        self.assertIsNone(bom.find('{*}components/{*}component/{*}authors'))

    def test_poetry_contacts(self) -> None:
        self.project.write_text(
            '[project]\nname = "other"\nauthors = [{name = "Other"}]\n'
            '[tool.poetry]\nname = "sample"\nversion = "1"\n'
            'authors = ["Team", "dev@example.org", "Jane <>", "Alex <a@example.org>, Pat <p@example.org>", '
            '"one@example.org <two@example.org>", "Team\\nMember", 42]\n',
            encoding='utf8')
        result = self._run('requirements', '-', '--pyproject', str(self.project), '--gather-authors')
        self.assertCountEqual(loads(result)['metadata']['component']['authors'],
                              [{'name': 'Team'}, {'email': 'dev@example.org'}])

    def test_duplicate_and_quoted_addresses(self) -> None:
        self.project.write_text(
            '[project]\nname = "sample"\nversion = "1"\n'
            'authors = [{name = "Zed"}, {name = "Ana"}, {name = "Zed"}, {email = \'"a..b"@example.org\'}]\n',
            encoding='utf8')
        args = ('requirements', '-', '--pyproject', str(self.project), '--gather-authors')
        legacy = loads(self._run(*args, '--sv', '1.5'))
        self.assertEqual('Zed & Ana & "a..b"@example.org', legacy['metadata']['component'].get('author'))
        modern = loads(self._run(*args, '--sv', '1.6'))
        self.assertCountEqual(modern['metadata']['component']['authors'],
                              [{'name': 'Zed'}, {'name': 'Ana'}, {'email': '"a..b"@example.org'}])

    def test_static_authors_in_extensible_list(self) -> None:
        self.project.write_text(
            '[project]\nname = "sample"\ndynamic = ["authors"]\n'
            'authors = [{name = "李明"}, {name = "Zoë", email = "zoe@example.org"}]\n', encoding='utf8')
        args = ('requirements', '-', '--pyproject', str(self.project), '--gather-authors')
        root = loads(self._run(*args))['metadata']['component']
        self.assertCountEqual(root['authors'], [{'name': '李明'}, {'name': 'Zoë', 'email': 'zoe@example.org'}])
        legacy = loads(self._run(*args, '--sv', '1.2'))['metadata']['component']
        self.assertEqual('李明 & Zoë', legacy['author'])

    def test_skip_invalid_or_missing_project_authors(self) -> None:
        for fields in ('authors = ["wrong format"]', 'authors = [{}]', 'authors = [{ name = 7 }]',
                       'authors = [{ name = "Last, First" }]', 'authors = [{ email = "<dev@example.org>" }]',
                       'authors = [{ name = "Team <one@example.org>", email = "two@example.org" }]',
                       'authors = [{ name = "one@example.org", email = "two@example.org" }]',
                       'authors = [{ name = "Team\\nMember" }]',
                       'dynamic = ["authors"]', 'maintainers = [{name = "Hidden"}]'):
            with self.subTest(fields=fields):
                self.project.write_text(f'[project]\nname = "sample"\n{fields}\n', encoding='utf8')
                result = self._run('requirements', '-', '--pyproject', str(self.project), '--gather-authors')
                self.assertNotIn('authors', loads(result)['metadata']['component'])

    def test_manifest_mailbox_comments(self) -> None:
        for table, entry in (('project', '{email = "dev@example.org (other@example.org)"}'),
                             ('tool.poetry', '"dev@example.org (other@example.org)"')):
            with self.subTest(table=table):
                self.project.write_text(
                    f'[{table}]\nname = "sample"\nversion = "1"\nauthors = [{entry}]\n', encoding='utf8')
                args = ('requirements', '-', '--pyproject', str(self.project), '--gather-authors')
                result = self._run(*args)
                self.assertNotIn('other@example.org', result)
                self.assertEqual([{'email': 'dev@example.org'}], loads(result)['metadata']['component']['authors'])
                legacy = loads(self._run(*args, '--sv', '1.5'))['metadata']['component']
                self.assertEqual('dev@example.org', legacy['author'])

    def test_distribution_metadata(self) -> None:
        dist = self.root / 'example-1.dist-info'
        dist.mkdir()
        (dist / 'METADATA').write_text(
            'Metadata-Version: 2.1\nName: example\nVersion: 1\nAuthor: Team\n'
            'Author-email: "Fang, Lin" <lin@example.org>, "a..b"@example.org\n'
            'Maintainer: Other Team\n', encoding='utf8')
        with patch('cyclonedx_py._internal.environment.sys_path', [str(self.root)]):
            args = ('environment', '--pyproject', str(self.project))
            before = loads(self._run(*args))
            after = loads(self._run(*args, '--gather-authors'))
            legacy = loads(self._run(*args, '--gather-authors', '--sv', '1.5'))
        self.assertEqual('Team', legacy['components'][0]['author'])
        self.assertCountEqual(after['components'][0].pop('authors'), [
            {'name': 'Team'}, {'name': 'Fang, Lin', 'email': 'lin@example.org'}, {'email': '"a..b"@example.org'}])
        self.assertEqual(3, len(after['metadata']['component'].pop('authors')))
        self.assertEqual(before, after)

    def test_installed_root_does_not_supply_missing_manifest_authors(self) -> None:
        self.project.write_text('[project]\nname = "sample"\nversion = "1"\ndynamic = ["authors"]\n', encoding='utf8')
        dist = self.root / 'sample-1.dist-info'
        dist.mkdir()
        (dist / 'METADATA').write_text(
            'Metadata-Version: 2.1\nName: sample\nVersion: 1\nAuthor-email: private@example.org\n', encoding='utf8')
        with patch('cyclonedx_py._internal.environment.sys_path', [str(self.root)]):
            args = ('environment', '--pyproject', str(self.project))
            result = self._run(*args, '--gather-authors')
            self.assertNotIn('private@example.org', result)
            self.assertEqual('sample', loads(result)['metadata']['component']['name'])
            self.assertEqual(self._run(*args), result)

    def test_folded_header_and_repeat_contact(self) -> None:
        dist = self.root / 'example-1.dist-info'
        dist.mkdir()
        (dist / 'METADATA').write_text(
            'Metadata-Version: 2.1\nName: example\nVersion: 1\nAuthor: Ana\n Lee\n'
            'Author-email: Ana Lee <ana@example.org>,\n Ana Lee <other@example.org>, dev@example.org\n',
            encoding='utf8')
        with patch('cyclonedx_py._internal.environment.sys_path', [str(self.root)]):
            result = self._run('environment', '--gather-authors')
            legacy = self._run('environment', '--gather-authors', '--sv', '1.5')
        self.assertEqual('Ana Lee', loads(legacy)['components'][0]['author'])
        self.assertCountEqual(loads(result)['components'][0]['authors'], [
            {'name': 'Ana Lee', 'email': 'ana@example.org'}, {'name': 'Ana Lee', 'email': 'other@example.org'},
            {'email': 'dev@example.org'}])

    def test_invalid_optional_fields(self) -> None:
        dist = self.root / 'example-1.dist-info'
        dist.mkdir()
        (dist / 'METADATA').write_text(
            'Metadata-Version: 2.1\nName: example\nVersion: 1\nAuthor: Team\nAuthor-email: bad@\n', encoding='utf8')
        self.project.write_text(
            '[project]\nname = "sample"\nversion = "1"\nauthors = [{name = "A\\u0001B"}, {name = "Valid"}]\n',
            encoding='utf8')
        with patch('cyclonedx_py._internal.environment.sys_path', [str(self.root)]):
            args = ('environment', '--gather-authors', '--pyproject', str(self.project))
            self.assertIn('<name>Valid</name>', self._run(*args, '--of', 'XML'))
            result = loads(self._run(*args))
        self.assertEqual([{'name': 'Team'}], result['components'][0]['authors'])
        self.assertEqual([{'name': 'Valid'}], result['metadata']['component']['authors'])

    def test_distribution_mailboxes_without_name(self) -> None:
        dist = self.root / 'example-1.dist-info'
        dist.mkdir()
        (dist / 'METADATA').write_text(
            'Metadata-Version: 2.1\nName: example\nVersion: 1\n'
            'Author-email: "  " <dev@example.org>, " Ana " <ana@example.org>\n'
            'Author-email: Ana <ana@example.org>\n', encoding='utf8')
        with patch('cyclonedx_py._internal.environment.sys_path', [str(self.root)]):
            args = ('environment', '--gather-authors')
            modern = loads(self._run(*args))['components'][0]
            self.assertCountEqual(modern['authors'], [{'email': 'dev@example.org'},
                                                      {'name': 'Ana', 'email': 'ana@example.org'}])
            self.assertEqual('dev@example.org & Ana', loads(self._run(*args, '--sv', '1.2'))['components'][0]['author'])
            xml = ('environment', '--of', 'XML', '--sv', '1.1')
            self.assertEqual(self._run(*xml), self._run(*xml, '--gather-authors'))

    def test_repeated_author_headers(self) -> None:
        dist = self.root / 'example-1.dist-info'
        dist.mkdir()
        for other in ('Ana', 'Béa'):
            with self.subTest(other=other), patch('cyclonedx_py._internal.environment.sys_path', [str(self.root)]):
                (dist / 'METADATA').write_text(
                    'Metadata-Version: 2.1\nName: example\nVersion: 1\n'
                    f'Author: Ana\nAuthor: {other}\nAuthor-email: dev@example.org\n', encoding='utf8')
                args = ('environment', '--gather-authors')
                contacts = loads(self._run(*args))['components'][0]['authors']
                expected = [{'email': 'dev@example.org'}]
                if other == 'Ana':
                    expected.append({'name': 'Ana'})
                self.assertCountEqual(contacts, expected)
                legacy = loads(self._run(*args, '--sv', '1.5'))['components'][0]
                self.assertEqual('Ana' if other == 'Ana' else 'dev@example.org', legacy['author'])

    def test_conflicting_distributions(self) -> None:
        paths = []
        for author in ('First', 'Second'):
            dist = self.root / author / 'example-1.dist-info'
            dist.mkdir(parents=True)
            paths.append(str(dist.parent))
            (dist / 'METADATA').write_text(
                f'Metadata-Version: 2.1\nName: example\nVersion: 1\nAuthor: {author}\n', encoding='utf8')
        client = self.root / 'First' / 'client-1.dist-info'
        client.mkdir()
        (client / 'METADATA').write_text(
            'Metadata-Version: 2.1\nName: client\nVersion: 1\nRequires-Dist: example\n', encoding='utf8')
        for order in (paths, paths[::-1]):
            with patch('cyclonedx_py._internal.environment.sys_path', order):
                for version in ('1.5', '1.7'):
                    with self.subTest(version=version, order=order):
                        args = ('environment', '--sv', version)
                        before = self._run(*args)
                        bom = loads(before)
                        self.assertCountEqual(['client==1', 'example==1'], [c['bom-ref'] for c in bom['components']])
                        self.assertIn({'ref': 'client==1', 'dependsOn': ['example==1']}, bom['dependencies'])
                        self.assertEqual(before, self._run(*args, '--gather-authors'))

    def test_no_author_data_by_default(self) -> None:
        result = self._run('requirements', '-', '--pyproject', str(self.project))
        self.assertNotIn('ana@example.org', result)
        self.assertNotIn('Ana', result)
