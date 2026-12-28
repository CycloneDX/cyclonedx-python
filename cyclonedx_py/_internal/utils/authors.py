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


"""Translate declared Python authors into version-specific component metadata."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from email.errors import HeaderParseError, MessageDefect, ObsoleteHeaderDefect
from email.headerregistry import Address, AddressHeader, HeaderRegistry
from itertools import chain
from re import compile as re_compile
from typing import TYPE_CHECKING, Any, cast

from cyclonedx.model.contact import OrganizationalContact
from cyclonedx.schema import SchemaVersion

if TYPE_CHECKING:
    from cyclonedx.model.component import Component


_headers = HeaderRegistry()
_invalid_xml = re_compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')
_invalid_name = re_compile(r'[@\r\n]')
_invalid_project_name = re_compile(r'[,<>]')
_dot_edge = re_compile(r'^\.|\.\.|\.$')
# Poetry allows literal names such as "Team (EU)" and a single bracketed mailbox.
_poetry_mailbox = re_compile(r'([^<>]*)(?:<([^<>]+)>)?')
_parse_errors = (HeaderParseError, MessageDefect, ValueError, IndexError)


def _project_fields(entry: Any) -> tuple[str, str]:
    if not isinstance(entry, dict):
        raise ValueError('Expected an author table')
    name, email = entry.get('name', ''), entry.get('email', '')
    if not isinstance(name, str) or not isinstance(email, str) or _invalid_project_name.search(name):
        raise ValueError('Invalid project author name')
    return name, email


def _poetry_fields(entry: Any) -> tuple[str, str]:
    if not isinstance(entry, str):
        raise ValueError('Expected an author string')
    match = _poetry_mailbox.fullmatch(entry.strip())
    if not match:
        raise ValueError('Invalid Poetry mailbox')
    name, email = match.groups()
    if email is None:
        return ('', name) if '@' in name else (name, '')
    if not email.strip():
        raise ValueError('Empty mailbox')
    return name, email


def _contact(name: str, email: str) -> OrganizationalContact:
    if _invalid_name.search(name):
        raise ValueError('Invalid author name')
    name, email = name.strip(), email.strip()
    if not any((name, email)) or _invalid_xml.search(name + email):
        raise ValueError('Invalid author contact')
    if email:
        # Discard comments that may contain unrelated personal details.
        email = _addr_spec(Address(addr_spec=email))
    return OrganizationalContact(name=name or None, email=email or None)


def _addr_spec(address: Address) -> str:
    if not all((address.username, address.domain)):
        raise ValueError('Incomplete mailbox')
    # Address.addr_spec can remove required quotes around a non-dot-atom local part.
    if not address.addr_spec.startswith('"') and _dot_edge.search(address.username):
        return f'"{address.username}"@{address.domain}'
    return address.addr_spec


def _contacts(value: str) -> Iterator[OrganizationalContact]:
    # Parse the entire From field. A single-address parser could silently discard
    # a second person or accept the first fragment of an ambiguous declaration.
    try:
        header = _headers('From', ' '.join(value.splitlines()))
    except _parse_errors:
        return
    if any(not isinstance(d, ObsoleteHeaderDefect) for d in header.defects):
        return
    addresses = cast(AddressHeader, header)
    if any(group.display_name is not None for group in addresses.groups):
        return
    for address in addresses.addresses:
        if _invalid_xml.search(str(address)):
            continue
        with suppress(ValueError):
            yield OrganizationalContact(name=address.display_name.strip() or None, email=_addr_spec(address))


def _set_authors(component: 'Component', schema: SchemaVersion,
                 contacts: Iterable[OrganizationalContact]) -> None:
    if schema >= SchemaVersion.V1_6:
        component.authors.update(contacts)
    elif schema >= SchemaVersion.V1_2:
        labels = (c.name or c.email for c in dict.fromkeys(contacts))
        component.author = ' & '.join(filter(None, labels)) or None


def _manifest_contacts(entries: Any, parse: Callable[[Any], tuple[str, str]]) -> Iterator[OrganizationalContact]:
    # PEP 808 allows the backend to append to a statically declared list.
    if not isinstance(entries, list):
        return
    for entry in entries:
        # One malformed optional contact should not discard valid siblings.
        with suppress(*_parse_errors):
            yield _contact(*parse(entry))


def add_project_authors(component: 'Component', project: dict[str, Any], schema: SchemaVersion) -> None:
    _set_authors(component, schema, _manifest_contacts(project.get('authors'), _project_fields))


def add_poetry_authors(component: 'Component', poetry: dict[str, Any], schema: SchemaVersion) -> None:
    _set_authors(component, schema, _manifest_contacts(poetry.get('authors'), _poetry_fields))


def add_metadata_authors(component: 'Component', schema: SchemaVersion,
                         author: str, emails: tuple[str, ...]) -> None:
    # Author is free text. It cannot be paired positionally with Author-email.
    author = ' '.join(map(str.strip, author.splitlines())).strip()
    if _invalid_xml.search(author):
        author = ''
    if author and SchemaVersion.V1_2 <= schema < SchemaVersion.V1_6:
        component.author = author
        return
    contacts = list(chain.from_iterable(map(_contacts, emails)))
    if author and not any(c.name == author for c in contacts):
        contacts.append(OrganizationalContact(name=author))
    _set_authors(component, schema, contacts)
