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

from email.errors import HeaderParseError, MessageDefect, ObsoleteHeaderDefect
from email.headerregistry import Address, AddressHeader, HeaderRegistry
from re import compile as re_compile
from typing import TYPE_CHECKING, Any, Optional, cast

from cyclonedx.model.contact import OrganizationalContact
from cyclonedx.schema import SchemaVersion

if TYPE_CHECKING:
    from cyclonedx.model.component import Component


_headers = HeaderRegistry()
_invalid_xml = re_compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def _contact(name: str, email: str) -> Optional[OrganizationalContact]:
    if any(c in name for c in '@\r\n'):
        return None
    name, email = name.strip(), email.strip()
    if not (name or email) or _invalid_xml.search(name) or _invalid_xml.search(email):
        return None
    if email:
        try:
            address = Address(addr_spec=email)
        except (HeaderParseError, MessageDefect, ValueError, IndexError):
            return None
        if not address.username or not address.domain:
            return None
        # An address comment can contain unrelated contact details.
        email = _addr_spec(address)
    return OrganizationalContact(name=name or None, email=email or None)


def _addr_spec(address: Address) -> str:
    # Address.addr_spec can remove required quotes around a non-dot-atom local part.
    local = address.username
    if not address.addr_spec.startswith('"') and (local.startswith('.') or local.endswith('.') or '..' in local):
        return f'"{local}"@{address.domain}'
    return address.addr_spec


def _contacts(value: str) -> list[OrganizationalContact]:
    # Parse the entire From field. A single-address parser could silently discard
    # a second person or accept the first fragment of an ambiguous declaration.
    try:
        header = _headers('From', value)
    except (HeaderParseError, MessageDefect, ValueError, IndexError):
        return []
    if any(not isinstance(d, ObsoleteHeaderDefect) for d in header.defects):
        return []
    addresses = cast(AddressHeader, header)
    if any(group.display_name is not None for group in addresses.groups):
        return []
    return [OrganizationalContact(name=a.display_name.strip() or None, email=_addr_spec(a))
            for a in addresses.addresses if a.username and a.domain and not _invalid_xml.search(str(a))]


def _set_authors(component: 'Component', schema: SchemaVersion,
                 contacts: list[OrganizationalContact]) -> None:
    if schema >= SchemaVersion.V1_6:
        component.authors.update(contacts)
    elif schema >= SchemaVersion.V1_2:
        labels = (c.name or c.email for c in dict.fromkeys(contacts))
        component.author = ' & '.join(filter(None, labels)) or None


def add_project_authors(component: 'Component', project: dict[str, Any], schema: SchemaVersion) -> None:
    # https://packaging.python.org/en/latest/specifications/pyproject-toml/#authors-maintainers
    authors = project.get('authors')
    # PEP 808 allows the backend to append to a statically declared list.
    if not isinstance(authors, list):
        return
    contacts = []
    for entry in authors:
        if not isinstance(entry, dict):
            continue
        name, email = entry.get('name', ''), entry.get('email', '')
        if not isinstance(name, str) or not isinstance(email, str) or any(c in name for c in ',<>'):
            continue
        if contact := _contact(name, email):
            contacts.append(contact)
    _set_authors(component, schema, contacts)


def add_poetry_authors(component: 'Component', poetry: dict[str, Any], schema: SchemaVersion) -> None:
    authors = poetry.get('authors')
    if not isinstance(authors, list):
        return
    contacts = []
    for entry in authors:
        if not isinstance(entry, str) or not (text := entry.strip()):
            continue
        # Poetry's name is literal, including parentheses that From would treat as comments.
        if '<' in text or '>' in text:
            if text.count('<') != 1 or text.count('>') != 1 or not text.endswith('>'):
                continue
            name, email = text[:-1].split('<')
            if not email.strip():
                continue
        else:
            name, email = ('', text) if '@' in text else (text, '')
        if contact := _contact(name, email):
            contacts.append(contact)
    _set_authors(component, schema, contacts)


def add_metadata_authors(component: 'Component', schema: SchemaVersion,
                         author: str, emails: tuple[str, ...]) -> None:
    # Author is free text. It cannot be paired positionally with Author-email.
    author = ' '.join(line.strip() for line in author.splitlines()).strip()
    if _invalid_xml.search(author):
        author = ''
    if author and SchemaVersion.V1_2 <= schema < SchemaVersion.V1_6:
        component.author = author
        return
    contacts = [contact for value in emails for contact in _contacts(' '.join(value.splitlines()))]
    if author and not any(c.name == author for c in contacts):
        contacts.append(OrganizationalContact(name=author))
    _set_authors(component, schema, contacts)
