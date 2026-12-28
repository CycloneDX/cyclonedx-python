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


"""Parse Python author contacts without guessing associations between names and addresses."""

from collections.abc import Callable, Iterator
from contextlib import suppress
from email.errors import HeaderParseError, MessageDefect, ObsoleteHeaderDefect
from email.headerregistry import Address, AddressHeader, HeaderRegistry
from operator import attrgetter
from re import compile as re_compile
from typing import Any, cast

from cyclonedx.model.contact import OrganizationalContact

_headers = HeaderRegistry()
empty_or_invalid_xml = re_compile(r'^$|[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')
_dot_edge = re_compile(r'^\.|\.\.|\.$')
_parse_errors = (HeaderParseError, MessageDefect, ValueError, IndexError)


def _addr_spec(address: Address) -> str:
    if not all((address.username, address.domain)):
        raise ValueError('Incomplete mailbox')
    # Address.addr_spec can remove required quotes around a non-dot-atom local part.
    if not address.addr_spec.startswith('"') and _dot_edge.search(address.username):
        return f'"{address.username}"@{address.domain}'
    return address.addr_spec


def mailboxes(value: str) -> Iterator[tuple[OrganizationalContact, str]]:
    # Treat the entire header as one address list. Never guess the members of a group.
    with suppress(*_parse_errors):
        header = _headers('From', ' '.join(value.splitlines()))
        if any(not isinstance(d, ObsoleteHeaderDefect) for d in header.defects):
            return
        addresses = cast(AddressHeader, header)
        if set(map(attrgetter('display_name'), addresses.groups)) - {None}:
            return
        for address in addresses.addresses:
            if empty_or_invalid_xml.search(str(address)):
                continue
            with suppress(ValueError):
                name = address.display_name.strip()
                email = _addr_spec(address)
                yield OrganizationalContact(name=name or None, email=email), name or email


def manifest_contacts(entries: Any, parse: Callable[[Any], tuple[str, str]]
                      ) -> Iterator[tuple[OrganizationalContact, str]]:
    # PEP 808 allows the backend to append to a statically declared list.
    if not isinstance(entries, list):
        return
    for entry in entries:
        # A malformed optional entry must not discard valid siblings.
        with suppress(TypeError, *_parse_errors):
            name, email = parse(entry)
            name, email = str.strip(name), str.strip(email)
            if empty_or_invalid_xml.search(name + email):
                continue
            if email:
                # Discard comments that may contain unrelated personal details.
                email = _addr_spec(Address(addr_spec=email))
            yield OrganizationalContact(name=name or None, email=email or None), name or email


# Keep the environment builder working until it switches to metadata2authors.
def add_metadata_authors(component: Any, schema: Any, author: str, emails: tuple[str, ...]) -> None:
    from .cdx import set_authors
    from .packaging import metadata2authors

    set_authors(component, schema, metadata2authors(author, emails, schema))
