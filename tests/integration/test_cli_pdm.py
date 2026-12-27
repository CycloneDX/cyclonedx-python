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
from os.path import join
from unittest import TestCase

from tests import INFILES_DIRECTORY
from tests.integration import run_cli


class TestCliPdm(TestCase):

    def test_default_group_only(self) -> None:
        projectdir = join(INFILES_DIRECTORY, 'pdm', 'group-deps')
        res, out, err = run_cli('pdm', '--of', 'JSON', '-o=-', projectdir)
        self.assertEqual(0, res, err)

        bom = json_loads(out)
        root = bom['metadata']['component']
        self.assertEqual(('pdm-groups', '0.1.0'), (root['name'], root['version']))
        self.assertCountEqual([
            ('python-dateutil', '2.9.0.post0', 'pkg:pypi/python-dateutil@2.9.0.post0'),
            ('six', '1.17.0', 'pkg:pypi/six@1.17.0'),
        ], [(c['name'], c['version'], c['purl']) for c in bom['components']])

        # six is a direct dev dependency, but only transitive in the default group.
        names = {c['bom-ref']: c['name'] for c in (root, *bom['components'])}
        graph = {
            names[d['ref']]: [names[ref] for ref in d.get('dependsOn', [])]
            for d in bom['dependencies']
        }
        self.assertEqual({
            'pdm-groups': ['python-dateutil'],
            'python-dateutil': ['six'],
            'six': [],
        }, graph)
