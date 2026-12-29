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


from json import loads as json_loads
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from cyclonedx.schema import OutputFormat, SchemaVersion
from ddt import ddt, named_data

from tests import INFILES_DIRECTORY, SUPPORTED_OF_SV, SnapshotMixin, make_comparable
from tests.integration import run_cli

PROJECTS = Path(INFILES_DIRECTORY, 'pdm')


@ddt
class TestCliPdm(TestCase, SnapshotMixin):

    def test_help(self) -> None:
        res, out, err = run_cli('pdm', '--help')
        self.assertEqual(0, res, err)
        self.assertIn('pdm.lock', out)

    @named_data(*(
        (f'{project.name}-{sv.name}-{of.name}', project, sv, of)
        for project in sorted(PROJECTS.iterdir()) if (project / 'pdm.lock').is_file()
        for of, sv in SUPPORTED_OF_SV
    ))
    def test_plain_as_expected(self, project: Path, sv: SchemaVersion, of: OutputFormat) -> None:
        res, out, err = run_cli(
            'pdm', '-vvv', '--sv', sv.to_version(), '--of', of.name,
            '--output-reproducible', '--validate', '-o=-', str(project))
        self.assertEqual(0, res, err)
        self.assertEqualSnapshot(make_comparable(out, of),
                                 f'pdm/plain_{project.name}_{sv.to_version()}.{of.name.lower()}')

    def test_output_file_and_short_purls(self) -> None:
        with TemporaryDirectory() as tmp:
            target = Path(tmp, 'bom.json')
            res, out, err = run_cli(
                'pdm', '--mc-type', 'library', '--short-PURLs', '--no-validate',
                '--output-file', str(target), str(PROJECTS / 'sources'))
            self.assertEqual(0, res, err)
            self.assertEqual('', out)
            bom = json_loads(target.read_text(encoding='utf-8'))
        self.assertEqual('library', bom['metadata']['component']['type'])
        purls = {c['name']: c.get('purl') for c in bom['components']}
        self.assertEqual('pkg:pypi/repo@2.0', purls['repo'])
        self.assertEqual('pkg:pypi/archive@1.0', purls['archive'])
        self.assertIsNone(purls['local'])

    def test_missing_files(self) -> None:
        with TemporaryDirectory() as tmp:
            res, _, err = run_cli('pdm', tmp)
            self.assertNotEqual(0, res)
            self.assertIn('Could not open pyproject file', err)
            Path(tmp, 'pyproject.toml').write_text('[project]\nname = "app"', encoding='utf-8')
            res, _, err = run_cli('pdm', tmp)
            self.assertNotEqual(0, res)
            self.assertIn('Could not open lock file', err)

    @named_data(
        ('unsupported', '4.2.0', 'groups = ["default"]', 'lock_version'),
        ('wrong-format', '99.0.0', '', 'lock_version'),
        ('invalid-groups', '4.5.0', 'groups = "default"', 'list of groups'),
        ('no-default', '4.5.0', 'groups = ["dev"]', 'default'),
        ('no-membership', '4.5.0', 'groups = ["default", "dev"]', 'inherit_metadata'),
        ('missing-version', '4.5.0', 'groups = ["default"]', 'Missing version'),
    )
    def test_bad_lock(self, version: str, groups: str, message: str) -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_bytes((PROJECTS / 'group-deps' / 'pyproject.toml').read_bytes())
            Path(tmp, 'pdm.lock').write_text(
                f'[metadata]\nlock_version = "{version}"\n{groups}\n[[package]]\nname = "lib"\n',
                encoding='utf-8')
            res, _, err = run_cli('pdm', tmp)
            self.assertNotEqual(0, res)
            self.assertIn(message, err)

    @named_data(
        ('unconditional', 'missing-lib'),
        ('conditional', "missing-lib; python_version >= '3.9'"),
        ('substring', "missing-lib; 'lin' in sys_platform"),
    )
    def test_incomplete_lock(self, dependency: str) -> None:
        with TemporaryDirectory() as tmp:
            project = PROJECTS / 'linux-only'
            Path(tmp, 'pyproject.toml').write_bytes((project / 'pyproject.toml').read_bytes())
            Path(tmp, 'pdm.lock').write_text(
                (project / 'pdm.lock').read_text(encoding='utf-8') + f'dependencies = ["{dependency}"]\n',
                encoding='utf-8')
            res, out, err = run_cli('pdm', tmp)
            self.assertNotEqual(0, res)
            self.assertEqual('', out)
            self.assertIn('No matching production package for missing-lib', err)

    @named_data(
        ('project-relative', '', './path with spaces'),
        ('drive', 'file:///C:/src/pkg', 'C:/src/pkg'),
        ('network', 'file://server/share/pkg', '//server/share/pkg'),
    )
    def test_local_paths(self, url: str, path: str) -> None:
        with TemporaryDirectory() as tmp:
            if not url:
                url = Path(tmp, path).as_uri()
            Path(tmp, 'pyproject.toml').write_text(
                f'[project]\nname = "app"\nversion = "1"\ndependencies = ["local @ {url}"]\n', encoding='utf-8')
            Path(tmp, 'pdm.lock').write_text(
                '[metadata]\nlock_version = "4.5.0"\ngroups = ["default"]\n'
                f'[[package]]\nname = "local"\nversion = "1"\npath = "{path}"\n', encoding='utf-8')
            res, out, err = run_cli('pdm', '--of', 'JSON', '-o=-', tmp)
            self.assertEqual(0, res, err)
            local, = json_loads(out)['components']
            self.assertEqual('local', local['name'])
            self.assertNotIn('purl', local)
            self.assertNotIn(path, out)

    @named_data(
        ('extra', 'lib[tls]', '', '', 'lib[tls]'),
        ('partial-python', "lib; python_version >= '3.9'", 'requires_python = ">=3.9,<3.12"',
         "python_version >= '3.11'", 'lib'),
        ('partial-package', 'lib', 'requires_python = ">=3.9,<3.12"', '', 'lib', '>=3.10'),
        ('incompatible-package', 'lib', 'requires_python = ">=3.11,<3.12"', '', 'lib', '<3.10'),
        ('partial-platform', 'lib', 'platform = "linux"\n[[metadata.targets]]\nplatform = "windows"',
         "sys_platform == 'linux'", 'lib'),
        ('mixed-targets', 'lib', 'platform = "windows"\nrequires_python = ">=3.11,<3.12"\n'
         '[[metadata.targets]]\nrequires_python = ">=3.9,<3.10"', "sys_platform == 'linux'", 'lib'),
        ('mixed-condition', "lib; sys_platform == 'win32' or python_version < '3.10'",
         'requires_python = ">=3.9,<3.12"', "sys_platform == 'linux'", 'lib'),
    )
    def test_incomplete_targets(self, dependency: str, targets: str, marker: str,
                                missing: str, requires_python: str = '') -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_text(
                f'[project]\nname = "app"\nversion = "1"\ndependencies = ["{dependency}"]\n', encoding='utf-8')
            Path(tmp, 'pdm.lock').write_text(
                '[metadata]\nlock_version = "4.5.0"\ngroups = ["default"]\n'
                f'[[metadata.targets]]\n{targets}\n[[package]]\nname = "lib"\nversion = "1"\nmarker = "{marker}"\n'
                f'requires_python = "{requires_python}"\n',
                encoding='utf-8')
            res, out, err = run_cli('pdm', tmp)
            self.assertNotEqual(0, res)
            self.assertEqual('', out)
            self.assertIn(f'No matching production package for {missing}', err)

    @named_data(
        ('target', '>=3.9', '>=3.11,<3.12', ('2.0',)),
        ('project', '>=3.9,<3.10', '>=3.8', ('1.0',)),
        ('both', '>=3.9', '>=3.9,<3.12', ('1.0', '2.0')),
        ('disjoint', '>=3.11', '<3.10', ()),
    )
    def test_package_requires_python(self, project: str, target: str, versions: tuple[str, ...]) -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_text(
                f'[project]\nname = "app"\nversion = "1"\nrequires-python = "{project}"\ndependencies = ["pkg"]\n',
                encoding='utf-8')
            Path(tmp, 'pdm.lock').write_text(
                '[metadata]\nlock_version = "4.5.0"\ngroups = ["default"]\n'
                f'[[metadata.targets]]\nrequires_python = "{target}"\n'
                '[[package]]\nname = "pkg"\nversion = "1.0"\nrequires_python = "<3.10"\ndependencies = ["child"]\n'
                '[[package]]\nname = "pkg"\nversion = "2.0"\nrequires_python = ">=3.10"\ndependencies = ["child"]\n'
                '[[package]]\nname = "child"\nversion = "1.0"\nrequires_python = "<3.10"\n'
                '[[package]]\nname = "child"\nversion = "2.0"\nrequires_python = ">=3.10"\n',
                encoding='utf-8')
            res, out, err = run_cli('pdm', '--of', 'JSON', '-o=-', tmp)
            if not versions:
                self.assertNotEqual(0, res)
                self.assertEqual('', out)
                self.assertIn('No pdm.lock target', err)
                return
            self.assertEqual(0, res, err)
            bom = json_loads(out)
            expected = {'app': {f'pkg@{v}' for v in versions}}
            for version in versions:
                expected[f'pkg@{version}'] = {f'child@{version}'}
                expected[f'child@{version}'] = set()
            self.assertCountEqual(set(expected) - {'app'}, [c['bom-ref'] for c in bom['components']])
            self.assertEqual(expected, {d['ref']: set(d.get('dependsOn', ())) for d in bom['dependencies']})

    def test_platforms_outside_the_lock_target_aliases(self) -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_text(
                '[project]\nname = "app"\nversion = "1"\n'
                'dependencies = ["unix; sys_platform == \'sunos5\'", "bsd; sys_platform == \'freebsd14\'"]\n',
                encoding='utf-8')
            Path(tmp, 'pdm.lock').write_text(
                '[metadata]\nlock_version = "4.5.0"\ngroups = ["default"]\n'
                '[[package]]\nname = "unix"\nversion = "1"\ndependencies = ["helper; sys_platform in \'sunos5\'",'
                '"absent; \'sunos\' not in sys_platform"]\n'
                '[[package]]\nname = "bsd"\nversion = "1"\ndependencies = ["absent; platform_system != \'FreeBSD\'",'
                '"helper; \'freebsd\' in sys_platform"]\n'
                '[[package]]\nname = "helper"\nversion = "1"\n', encoding='utf-8')
            res, out, err = run_cli('pdm', tmp)
            self.assertEqual(0, res, err)
            graph = {d['ref']: d.get('dependsOn', []) for d in json_loads(out)['dependencies']}
            self.assertEqual(['helper@1'], graph['unix@1'])
            self.assertEqual(['helper@1'], graph['bsd@1'])

    @named_data(('equivalent', '>=3.11,<3.12'), ('overlap', '>=3.9,<3.12'))
    def test_extras_with_python_conditions(self, target: str) -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_text(
                '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.9"\n'
                'dependencies = ["pkg[a]", "pkg[b]; python_version >= \'3.10\'"]\n', encoding='utf-8')
            Path(tmp, 'pdm.lock').write_text(
                '[metadata]\nlock_version = "4.5.0"\ngroups = ["default"]\n'
                f'[[metadata.targets]]\nrequires_python = "{target}"\n'
                '[[package]]\nname = "pkg"\nversion = "1"\n'
                '[[package]]\nname = "pkg"\nversion = "1"\nextras = ["a"]\nrequires_python = "<3.10"\n'
                '[[package]]\nname = "pkg"\nversion = "1"\nextras = ["a", "b"]\nrequires_python = ">=3.10"\n'
                'dependencies = ["pkg==1", "child"]\n'
                '[[package]]\nname = "child"\nversion = "1"\n', encoding='utf-8')
            res, out, err = run_cli('pdm', tmp)
            self.assertEqual(0, res, err)
            graph = {d['ref']: d.get('dependsOn', []) for d in json_loads(out)['dependencies']}
            self.assertEqual(['child@1'], graph['pkg@1'])

    def test_extra_selects_its_own_base_version(self) -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_text(
                '[project]\nname = "app"\nversion = "1"\ndependencies = ["pkg[x]"]\n', encoding='utf-8')
            Path(tmp, 'pdm.lock').write_text(
                '[metadata]\nlock_version = "4.5.0"\ngroups = ["default"]\n'
                '[[package]]\nname = "pkg"\nversion = "1"\ndependencies = ["old"]\n'
                '[[package]]\nname = "old"\nversion = "1"\n'
                '[[package]]\nname = "pkg"\nversion = "2"\ndependencies = ["new"]\n'
                '[[package]]\nname = "new"\nversion = "1"\n'
                '[[package]]\nname = "pkg"\nversion = "2"\nextras = ["x"]\ndependencies = ["pkg==2"]\n',
                encoding='utf-8')
            res, out, err = run_cli('pdm', tmp)
            self.assertEqual(0, res, err)
            graph = {d['ref']: d.get('dependsOn', []) for d in json_loads(out)['dependencies']}
            self.assertEqual({'app': ['pkg@2'], 'pkg@2': ['new@1'], 'new@1': []}, graph)

    def test_only_reachable_distribution_files(self) -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_text(
                '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.9,<3.12"\n'
                'dependencies = ["parent; python_version >= \'3.10\'"]\n', encoding='utf-8')
            lock = ('[metadata]\nlock_version = "4.5.0"\ngroups = ["default"]\n'
                    '[[package]]\nname = "parent"\nversion = "1"\ndependencies = ["pkg"]\n')
            for label, constraint in (('first', '<3.10'), ('second', '>=3.10')):
                lock += ('[[package]]\nname = "pkg"\nversion = "1"\n'
                         f'requires_python = "{constraint}"\nsummary = "{label}"\n'
                         f'files = [{{file = "{label}.whl", hash = "sha256:{"a" * 64}"}}]\n')
            Path(tmp, 'pdm.lock').write_text(lock, encoding='utf-8')
            res, out, err = run_cli('pdm', tmp)
            self.assertEqual(0, res, err)
            pkg, = (c for c in json_loads(out)['components'] if c['name'] == 'pkg')
            self.assertEqual('second', pkg['description'])
            self.assertEqual(['second.whl'], [ref['url'] for ref in pkg['externalReferences']])

    @named_data(
        ('missing-name', '[project]\nversion = "1"', 'Expected a named [project]'),
        ('bad-requirement', '[project]\nname = "app"\ndependencies = ["?"]', 'Invalid PDM dependency'),
        ('bad-override', '[project]\nname = "app"\ndependencies = ["required"]\n'
                         '[tool.pdm.resolution.overrides]\nrequired = "??"', 'Invalid PDM override'),
    )
    def test_bad_project(self, config: str, message: str) -> None:
        with TemporaryDirectory() as tmp:
            Path(tmp, 'pyproject.toml').write_text(config, encoding='utf-8')
            Path(tmp, 'pdm.lock').write_bytes((PROJECTS / 'linux-only' / 'pdm.lock').read_bytes())
            res, _, err = run_cli('pdm', tmp)
            self.assertNotEqual(0, res)
            self.assertIn(message, err)
