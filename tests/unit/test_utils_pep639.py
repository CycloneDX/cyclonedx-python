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

from base64 import b64encode
from importlib.metadata import Distribution
from logging import getLogger
from os import makedirs
from os.path import join
from tempfile import TemporaryDirectory
from unittest import TestCase

from cyclonedx.model import Encoding
from cyclonedx.model.license import DisjunctiveLicense, LicenseAcknowledgement
from ddt import ddt, named_data

from cyclonedx_py._internal.utils.pep639 import dist2licenses_from_files


@ddt
class TestUtilsPEP639(TestCase):

    @named_data(
        ('dist-info-root', ''),
        ('licenses-dir', 'licenses'),
        ('license-files-dir', 'license_files'),
    )
    def test_dist2licenses_from_files(self, license_dir: str) -> None:
        license_content = b'MIT License\n'
        with TemporaryDirectory() as tmpdir:
            dist_info = join(tmpdir, 'foo-1.0.dist-info')
            makedirs(join(dist_info, license_dir), exist_ok=True)
            with open(join(dist_info, 'METADATA'), 'w', encoding='utf8') as metadata_fh:
                metadata_fh.write('Metadata-Version: 2.4\n'
                                  'Name: foo\n'
                                  'Version: 1.0\n'
                                  'License-File: LICENSE\n')
            with open(join(dist_info, license_dir, 'LICENSE'), 'wb') as license_fh:
                license_fh.write(license_content)
            dist = Distribution.at(dist_info)
            licenses = list(dist2licenses_from_files(dist, getLogger(__name__)))
        self.assertEqual(1, len(licenses))
        license = licenses[0]  # noqa: A001
        self.assertIsInstance(license, DisjunctiveLicense)
        self.assertEqual('declared license file: LICENSE', license.name)
        self.assertIs(LicenseAcknowledgement.DECLARED, license.acknowledgement)
        self.assertIsNotNone(license.text)
        self.assertIs(Encoding.BASE_64, license.text.encoding)
        self.assertEqual(b64encode(license_content).decode('ascii'), license.text.content)
