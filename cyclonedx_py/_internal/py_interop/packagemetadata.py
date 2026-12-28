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

__all__ = ['PackageMetadata', 'AuthorFields', 'read_author_fields']

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: nocover
    import sys

    if sys.version_info >= (3, 10):
        from importlib.metadata import PackageMetadata
    else:
        from email.message import Message as PackageMetadata


AuthorFields = tuple[str, tuple[str, ...]]


def read_author_fields(metadata: 'PackageMetadata', previous: Optional[AuthorFields] = None) -> AuthorFields:
    # Do not pick an arbitrary name when repeated headers disagree.
    names = set(metadata.get_all('Author', ()))
    fields = (names.pop() if len(names) == 1 else '', tuple(metadata.get_all('Author-email', ())))
    # Compare raw fields before unfolding headers. Conflicts stay unattributed.
    return fields if previous in (None, fields) else ('', ())
