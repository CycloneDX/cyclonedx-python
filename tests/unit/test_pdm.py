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


from logging import getLogger
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from cyclonedx.model.bom import Bom
from cyclonedx.model.component import ComponentType

from cyclonedx_py._internal.pdm import PdmBB


def _build(dependencies: str, lock: str, *, version: str = '4.5.0', config: str = '') -> Bom:
    with TemporaryDirectory() as directory:
        Path(directory, 'pyproject.toml').write_text(
            '[project]\nname = "app"\nversion = "1.0"\n'
            f'dependencies = {dependencies}\n{config}', encoding='utf-8')
        Path(directory, 'pdm.lock').write_text(
            f'[metadata]\nlock_version = "{version}"\n' + lock, encoding='utf-8')
        builder = PdmBB(logger=getLogger(__name__))
        return builder(project_directory=directory, mc_type=ComponentType.APPLICATION)


def _graph(bom: Bom) -> dict[str, set[str]]:
    names = {c.bom_ref: f'{c.name}=={c.version}' for c in bom.components}
    if bom.metadata.component is not None:
        names[bom.metadata.component.bom_ref] = bom.metadata.component.name
    return {names[d.ref]: {names[t.ref] for t in d.dependencies} for d in bom.dependencies}


class TestPdm(TestCase):

    def test_file_and_git_references(self) -> None:
        bom = _build("""[
            "local @ file:///${PROJECT_ROOT}/local",
            "repo @ git+https://example.org/demo.git@main",
        ]""", """
            groups = ["default"]
            [[package]]
            name = "local"
            path = "./local"
            version = "1.0"
            [[package]]
            name = "repo"
            git = "https://example.org/demo.git"
            ref = "main"
            version = "2.0"
        """)
        self.assertEqual({'local==1.0', 'repo==2.0'}, _graph(bom)['app'])
        self.assertTrue(all(c.purl is None for c in bom.components))

    def test_configured_exclusion(self) -> None:
        bom = _build('["not_installed"]', """
            groups = ["default"]
            [[package]]
            name = "not-installed"
            version = "1.0"
        """, config='[tool.pdm.resolution]\nexcludes = ["not-installed"]')
        self.assertEqual({'app': set()}, _graph(bom))

    def test_lock_metadata(self) -> None:
        with self.assertRaisesRegex(ValueError, 'lock_version'):
            _build('[]', '', version='99.0.0')
        with self.assertRaisesRegex(ValueError, 'list of groups'):
            _build('[]', 'groups = "not-default"')
        with self.assertRaisesRegex(ValueError, 'Missing version'):
            _build('["lib"]', 'groups = ["default"]\n[[package]]\nname = "lib"')

    def test_incomplete_lock(self) -> None:
        with self.assertRaisesRegex(ValueError, 'missing-lib'):
            _build('["lib"]', """
                groups = ["default"]
                [[package]]
                name = "lib"
                version = "1.0"
                dependencies = ["missing-lib"]
            """)

    def test_project_and_lock_targets(self) -> None:
        bom = _build("""[
            "common", "old; python_version < '3.10'", "win; sys_platform == 'win32'",
            "old; platform_python_implementation == 'PyPy'"
        ]""", """
            groups = ["default"]
            [[metadata.targets]]
            platform = "linux"
            implementation = "cpython"
            [[package]]
            name = "common"
            version = "1.0"
            dependencies = ["old", "win"]
            [[package]]
            name = "old"
            version = "1.0"
            [[package]]
            name = "win"
            version = "1.0"
        """, config='requires-python = ">=3.10"')
        self.assertEqual({'common==1.0'}, _graph(bom)['app'])
        self.assertEqual({'old==1.0', 'win==1.0'}, _graph(bom)['common==1.0'])

    def test_redact_project_urls(self) -> None:
        bom = _build('[]', 'groups = ["default"]', config="""
            [project.urls]
            Homepage = "https://token@example.org/project?signature=secret"
            Local = "file:///home/person/project"
        """)
        root = bom.metadata.component
        assert root is not None  # nosec B101
        self.assertEqual(['https://example.org/project'], [str(ref.url) for ref in root.external_references])

    def test_parent_and_edge_markers(self) -> None:
        bom = _build('["client[tls]", "other", "backend"]', """
            groups = ["default"]
            [[package]]
            name = "client"
            version = "1.0"
            extras = ["tls"]
            marker = "sys_platform == 'win32'"
            dependencies = [
                "backend; extra == 'tls' or extra == 'https'",
                "other; extra == 'debug'",
            ]
            [[package]]
            name = "backend"
            version = "1.0"
            marker = "sys_platform == 'win32'"
            [[package]]
            name = "backend"
            version = "2.0"
            marker = "platform_system == 'Linux'"
            [[package]]
            name = "other"
            version = "1.0"
        """, version='4.6.0')
        graph = _graph(bom)
        self.assertEqual({'backend==1.0'}, graph['client==1.0'])
        self.assertIn('backend==2.0', graph['app'])

    def test_override(self) -> None:
        bom = _build('["lib<2"]', """
            groups = ["default"]
            [[package]]
            name = "lib"
            version = "2.0"
        """, config='[tool.pdm.resolution.overrides]\nlib = "==2.0"')
        self.assertEqual({'lib==2.0'}, _graph(bom)['app'])

    def test_artifacts(self) -> None:
        bom = _build('["lib"]', """
            groups = ["default"]
            [[package]]
            name = "lib"
            version = "1.0"
            files = [
                {url = "https://token@example.org/lib.whl?signature=secret", hash = "sha256:256A"},
                {url = "file:///home/user/lib.tar.gz", hash = "sha256:256B"},
            ]
        """.replace('256A', 'a' * 64).replace('256B', 'b' * 64))
        component, = bom.components
        self.assertEqual({
            'https://example.org/lib.whl': ['a' * 64],
            'lib.tar.gz': ['b' * 64],
        }, {str(ref.url): [h.content for h in ref.hashes] for ref in component.external_references})

    def test_conflicting_sources(self) -> None:
        with self.assertRaisesRegex(ValueError, 'Conflicting sources'):
            _build('["lib"]', """
                groups = ["default"]
                [[package]]
                name = "lib"
                version = "1.0"
                [[package]]
                name = "lib"
                version = "1.0"
                path = "../lib"
            """)

    def test_cross_platform_candidates(self) -> None:
        bom = _build('["compat>=1", "adapter"]', """
            groups = ["default"]
            [[package]]
            name = "compat"
            version = "1.0"
            marker = "sys_platform == 'win32'"
            [[package]]
            name = "compat"
            version = "2.0"
            marker = "sys_platform != 'win32'"
            dependencies = ["adapter; sys_platform != 'win32'"]
            [[package]]
            name = "adapter"
            version = "1.0"
            dependencies = ["compat<2; sys_platform == 'win32'"]
        """)
        graph = _graph(bom)
        self.assertEqual({'compat==1.0', 'compat==2.0', 'adapter==1.0'}, graph['app'])
        self.assertEqual({'compat==1.0'}, graph['adapter==1.0'])
        self.assertEqual({'adapter==1.0'}, graph['compat==2.0'])

    def test_merge_only_default_extras_with_base(self) -> None:
        bom = _build('["client[tls]", "shared"]', """
            groups = ["default", "dev"]
            [[package]]
            name = "client"
            version = "1.0"
            groups = ["default", "dev"]
            dependencies = ["core"]
            [[package]]
            name = "client"
            version = "1.0"
            extras = ["tls"]
            groups = ["default"]
            dependencies = ["client==1.0", "certs"]
            [[package]]
            name = "client"
            version = "1.0"
            extras = ["debug"]
            groups = ["dev"]
            dependencies = ["client==1.0", "shared"]
            [[package]]
            name = "core"
            version = "1.0"
            groups = ["default", "dev"]
            [[package]]
            name = "certs"
            version = "1.0"
            groups = ["default"]
            [[package]]
            name = "shared"
            version = "1.0"
            groups = ["default", "dev"]
        """)
        self.assertCountEqual(['client', 'core', 'certs', 'shared'], [c.name for c in bom.components])
        # shared is installed directly, but only the dev extra requires it.
        graph = _graph(bom)
        self.assertEqual({'client==1.0', 'shared==1.0'}, graph['app'])
        self.assertEqual({'core==1.0', 'certs==1.0'}, graph['client==1.0'])

    def test_default_group_not_locked(self) -> None:
        with self.assertRaisesRegex(ValueError, 'default'):
            _build('["lib"]', """
                groups = ["dev"]
                [[package]]
                name = "lib"
                version = "1.0"
                groups = ["dev"]
            """)

    def test_multiple_groups_require_package_groups(self) -> None:
        with self.assertRaisesRegex(ValueError, 'inherit_metadata'):
            _build('["lib"]', """
                groups = ["default", "dev"]
                [[package]]
                name = "lib"
                version = "1.0"
            """)

    def test_default_only_without_package_groups(self) -> None:
        bom = _build('["lib"]', """
            groups = ["default"]
            [[package]]
            name = "lib"
            version = "1.0"
        """)
        self.assertEqual({'lib==1.0'}, _graph(bom)['app'])
