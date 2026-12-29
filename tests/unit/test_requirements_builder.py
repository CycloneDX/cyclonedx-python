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


import logging
import os
from tempfile import TemporaryDirectory
from typing import Dict
from unittest import TestCase

from cyclonedx.model.component import Component, ComponentType

from cyclonedx_py._internal.requirements import RequirementsBB


class TestRequirementsBuilderDirectReferences(TestCase):
    # regression tests for https://github.com/CycloneDX/cyclonedx-python/issues/1172

    def _components(self, requirements: str, files: Dict[str, str] = None) -> Dict[str, Component]:
        with TemporaryDirectory() as tmp_dir:
            for rel_path, content in (files or {}).items():
                file_path = os.path.join(tmp_dir, rel_path)
                os.makedirs(os.path.dirname(file_path), exist_ok=True)
                with open(file_path, 'w', encoding='utf8') as fh:
                    fh.write(content)
            requirements_file = os.path.join(tmp_dir, 'requirements.txt')
            with open(requirements_file, 'w', encoding='utf8') as fh:
                fh.write(requirements)
            builder = RequirementsBB(
                logger=logging.getLogger(__name__),
                index_url='https://pypi.org/simple',
                extra_index_urls=())
            bom = builder(
                requirements_file=requirements_file,
                pyproject_file=None,
                mc_type=ComponentType.APPLICATION)
            return {component.name: component for component in bom.components}

    @staticmethod
    def _properties(component: Component) -> Dict[str, str]:
        return {prop.name: prop.value for prop in component.properties}

    def test_direct_url_wheel_version_from_filename(self) -> None:
        components = self._components(
            'kittentts @ https://github.com/KittenML/KittenTTS/releases/download/0.8.1/'
            'kittentts-0.8.1-py3-none-any.whl\n')
        component = components['kittentts']
        self.assertEqual('0.8.1', component.version)
        self.assertEqual('0.8.1', component.purl.version)

    def test_direct_url_archive_edge_cases(self) -> None:
        components = self._components(
            'demo-pkg @ https://example.invalid/demo_pkg-1.2%2Blocal-py3-none-any.whl?download=1#sha256=abc\n'
            'Demo_Pkg @ https://example.invalid/demo-pkg-2.0.tar.gz\n'
            'other-pkg @ https://example.invalid/other-pkg-2.0.zip?name=unrelated.whl\n')
        self.assertEqual('1.2+local', components['demo-pkg'].version)
        self.assertEqual('2.0', components['Demo_Pkg'].version)
        self.assertEqual('2.0', components['other-pkg'].version)

    def test_direct_url_name_mismatch_stays_unversioned(self) -> None:
        components = self._components(
            'demo-pkg @ https://example.invalid/other_pkg-9.0-py3-none-any.whl\n'
            'invalid-pkg @ https://example.invalid/invalid.whl\n'
            'urllib3 @ https://github.com/urllib3/urllib3/archive/refs/tags/2.2.0.zip\n')
        self.assertIsNone(components['demo-pkg'].version)
        self.assertIsNone(components['invalid-pkg'].version)
        self.assertIsNone(components['urllib3'].version)

    def test_unnamed_archive_url_gets_name_and_version(self) -> None:
        components = self._components(
            'https://files.pythonhosted.org/packages/78/23/'
            'f78fd8311e0f710fe1d065d50b92ce0057fe877b8ed7fd41b28ad6865bfc/numpy-1.26.1.tar.gz\n')
        component = components['numpy']
        self.assertEqual('1.26.1', component.version)
        self.assertEqual('1.26.1', component.purl.version)

    def test_vcs_commit_preserved_as_properties_not_version(self) -> None:
        components = self._components(
            'misaki @ git+https://github.com/NousResearch/misaki.git'
            '@f03fd2be7346952a83d3d4845c217fc7667f322d\n')
        component = components['misaki']
        self.assertIsNone(component.version)
        properties = self._properties(component)
        self.assertEqual(
            'f03fd2be7346952a83d3d4845c217fc7667f322d',
            properties['cdx:python:package:source:vcs:requested_revision'])
        self.assertEqual(
            'f03fd2be7346952a83d3d4845c217fc7667f322d',
            properties['cdx:python:package:source:vcs:commit_id'])
        self.assertIn('@f03fd2be7346952a83d3d4845c217fc7667f322d', component.purl.qualifiers['vcs_url'])

    def test_vcs_branch_and_tag_revisions(self) -> None:
        components = self._components(
            'git+https://github.com/path/to/package-two@master#egg=package-two\n'
            'git+https://github.com/path/to/package-four@releases/tag/v3.7.1#egg=package-four\n'
            'git+ssh://git@github.com/path/to/package-six@0.1#egg=package-six\n')
        self.assertEqual(
            'master',
            self._properties(components['package-two'])['cdx:python:package:source:vcs:requested_revision'])
        self.assertNotIn(
            'cdx:python:package:source:vcs:commit_id', self._properties(components['package-two']))
        self.assertEqual(
            'releases/tag/v3.7.1',
            self._properties(components['package-four'])['cdx:python:package:source:vcs:requested_revision'])
        self.assertEqual(
            '0.1',
            self._properties(components['package-six'])['cdx:python:package:source:vcs:requested_revision'])

    def test_editable_local_reads_pyproject_metadata(self) -> None:
        components = self._components(
            '-e ./src/backend/base\n',
            files={'src/backend/base/pyproject.toml': '[project]\nname = "base-pkg"\nversion = "1.4.2"\n'})
        component = components['base-pkg']
        self.assertEqual('1.4.2', component.version)
        self.assertEqual('true', self._properties(component)['cdx:python:package:source:local:editable'])

    def test_editable_local_without_metadata_warns_and_stays_unknown(self) -> None:
        with self.assertLogs(level=logging.WARNING) as logs:
            components = self._components('-e ./src/backend/base\n')
        component = components['unknown']
        self.assertIsNone(component.version)
        self.assertEqual('true', self._properties(component)['cdx:python:package:source:local:editable'])
        self.assertTrue(any('could not determine package name' in message for message in logs.output))

    def test_local_sdist_gets_name_and_version(self) -> None:
        components = self._components('./downloads/numpy-1.26.1.tar.gz\n')
        self.assertEqual('1.26.1', components['numpy'].version)
