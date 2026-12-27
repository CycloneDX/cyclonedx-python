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


from argparse import OPTIONAL, ArgumentParser
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from os.path import join
from posixpath import normpath
from re import fullmatch
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import unquote, urlsplit

from cyclonedx.contrib.hash.factories import HashTypeFactory
from cyclonedx.exception.model import InvalidUriException, UnknownHashTypeException
from cyclonedx.model import ExternalReference, ExternalReferenceType, XsUri
from cyclonedx.model.component import Component
from cyclonedx.model.dependency import Dependency
from dep_logic.markers import (
    AnyMarker,
    BaseMarker,
    EmptyMarker,
    MarkerExpression,
    MarkerUnion,
    MultiMarker,
    parse_marker,
)
from dep_logic.tags import EnvSpec
from packageurl import PackageURL
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet

from . import BomBuilder, PurlTypePypi
from .cli_common import add_argument_mc_type
from .utils.cdx import make_bom
from .utils.packaging import normalize_packagename
from .utils.pyproject import pyproject2component, pyproject_load
from .utils.secret import redact_auth_from_url
from .utils.toml import toml_loads

if TYPE_CHECKING:  # pragma: no cover
    from logging import Logger

    from cyclonedx.model.bom import Bom
    from cyclonedx.model.component import ComponentType


def _groups(record: dict[str, Any]) -> Optional[list[str]]:
    groups = record.get('groups')
    if groups is None:
        return None
    if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
        raise ValueError('Expected a list of groups in pdm.lock')
    return groups


def _production_packages(lock: dict[str, Any]) -> Iterator[dict[str, Any]]:
    # A group belongs to a resolution, not to a distribution. In particular, an
    # extras entry and its base package can belong to different groups.
    metadata = lock.get('metadata', {})
    version = metadata.get('lock_version')
    if not isinstance(version, str) or not fullmatch(r'4\.\d+\.\d+', version):
        raise ValueError('Expected a native PDM 4.x lock file with metadata.lock_version')
    groups = _groups(metadata)
    if groups is not None and 'default' not in groups:
        raise ValueError('The default dependency group is missing from pdm.lock')
    for package in lock.get('package', ()):
        membership = _groups(package)
        if membership is None:
            if groups != ['default']:
                raise ValueError('Cannot select production packages. Regenerate pdm.lock with inherit_metadata.')
        elif 'default' not in membership:
            continue
        yield package


def _python_marker(requires_python: str) -> BaseMarker:
    if not requires_python or requires_python == '*':
        return AnyMarker()
    return MultiMarker.of(*(parse_marker(f'python_full_version {spec.operator} "{spec.version}"')
                            for spec in SpecifierSet(requires_python)))


def _target_marker(target: dict[str, str]) -> BaseMarker:
    marker = _python_marker(target.get('requires_python', ''))
    env = EnvSpec.from_spec('', platform=target.get('platform'), implementation=target.get('implementation'))
    if env.platform:
        for key in ('sys_platform', 'platform_machine', 'platform_system', 'os_name'):
            marker &= parse_marker(f'{key} == "{getattr(env.platform, key)}"')
    if env.implementation:
        marker &= parse_marker(f'implementation_name == "{env.implementation.name}"')
        marker &= parse_marker(f'platform_python_implementation == "{env.implementation.capitalized}"')
    return marker


def _lock_marker(marker: BaseMarker, extras: Optional[set[str]] = None) -> BaseMarker:
    # Keep the target constraints symbolic, including when a dependency
    # uses a different platform variable than its parent.
    if isinstance(marker, (MarkerUnion, MultiMarker)):
        return marker.of(*(_lock_marker(part, extras) for part in marker.markers))
    if isinstance(marker, MarkerExpression) and marker.name == 'sys_platform' and marker.op == '==':
        system = {'win32': 'Windows', 'linux': 'Linux', 'darwin': 'Darwin'}.get(marker.value)
        if system:
            return marker & parse_marker(f'platform_system == "{system}"')
    # Lock format 4.6 retains extra conditions on individual edges.
    if extras is not None and not marker.only('extra').is_any():
        return AnyMarker() if marker.evaluate({'extra': extras}) else EmptyMarker()
    return marker


@dataclass
class _Distribution:
    component: Component
    source: dict[str, str]
    marker: BaseMarker


def _public_url(url: str) -> str:
    parsed = urlsplit(redact_auth_from_url(url))
    if parsed.scheme in ('http', 'https'):
        return parsed._replace(query='', fragment='').geturl()
    return ''


def _artifact_url(artifact: dict[str, str]) -> str:
    if 'file' in artifact:
        return artifact['file'].replace('\\', '/').split('/')[-1]
    parsed = urlsplit(redact_auth_from_url(artifact['url']))
    return _public_url(artifact['url']) or parsed.path.replace('\\', '/').split('/')[-1]


def _distribution_refs(package: dict[str, Any]) -> Iterator[ExternalReference]:
    hashes = HashTypeFactory()
    for artifact in package.get('files', ()):
        # A filename alone does not tell us which index supplied the file.
        url = _artifact_url(artifact)
        try:
            yield ExternalReference(type=ExternalReferenceType.DISTRIBUTION, url=XsUri(url),
                                    hashes=[hashes.from_composite_str(artifact['hash'])])
        except (InvalidUriException, UnknownHashTypeException):
            continue


class PdmBB(BomBuilder):

    @staticmethod
    def make_argument_parser(**kwargs: Any) -> ArgumentParser:
        p = ArgumentParser(description='Build an SBOM from a PDM project.\n'
                                       'Read the default dependency group from pdm.lock.',
                           **kwargs)
        add_argument_mc_type(p)
        p.add_argument('project_directory', metavar='<project-directory>', nargs=OPTIONAL, default='.',
                       help='Directory containing pyproject.toml and pdm.lock (default: current working directory)')
        return p

    def __init__(self, *, logger: 'Logger', **__: Any) -> None:
        self._logger = logger

    def __call__(self, *,  # type:ignore[override]
                 project_directory: str, mc_type: 'ComponentType', **__: Any) -> 'Bom':
        project_path = join(project_directory, 'pyproject.toml')
        project = pyproject_load(project_path)
        lock_path = join(project_directory, 'pdm.lock')
        try:
            with open(lock_path, encoding='utf-8') as fp:
                lock = toml_loads(fp.read())
        except OSError as err:
            raise ValueError(f'Could not open lock file: {lock_path}') from err

        if not project.get('project', {}).get('name'):
            raise ValueError('Expected a named [project] in pyproject.toml')
        bom = make_bom()
        metadata = dict(project['project'])
        metadata['urls'] = {label: safe for label, url in metadata.get('urls', {}).items()
                            if (safe := _public_url(url))}
        root = pyproject2component({'project': metadata}, ctype=mc_type, fpath=project_path,
                                   gather_license_texts=False, logger=self._logger)
        root.bom_ref.value = root.name
        bom.metadata.component = root
        resolution = project.get('tool', {}).get('pdm', {}).get('resolution', {})
        overrides = {normalize_packagename(k): v for k, v in resolution.get('overrides', {}).items()}
        excludes = {normalize_packagename(name) for name in resolution.get('excludes', ())}
        targets = lock.get('metadata', {}).get('targets', [])
        environment = _python_marker(metadata.get('requires-python', ''))
        if targets:
            environment &= MarkerUnion.of(*map(_target_marker, targets))
        by_name: dict[str, dict[str, _Distribution]] = defaultdict(dict)
        edges: list[tuple[Component, dict[str, Any]]] = [(root, metadata)]
        for entry in _production_packages(lock):
            name = normalize_packagename(entry['name'])
            if name in excludes:
                continue
            dist = self._merge(by_name[name], name, entry)
            edges.append((dist.component, entry))

        for versions in by_name.values():
            bom.components.update(dist.component for dist in versions.values())

        # Resolve after indexing all entries. An extras record may precede
        # its base, and a dependency can point back to an earlier package.
        graph = {c.bom_ref: Dependency(c.bom_ref) for c in (root, *bom.components)}
        for component, entry in edges:
            for target in self._resolve(entry, by_name, overrides, excludes, environment):
                if component is not target:
                    graph[component.bom_ref].dependencies.add(Dependency(target.bom_ref))
        bom.dependencies.update(graph.values())
        return bom

    @staticmethod
    def _merge(versions: dict[str, _Distribution], name: str, entry: dict[str, Any]) -> _Distribution:
        version = entry.get('version')
        if not isinstance(version, str) or not version:
            raise ValueError(f'Missing version for {name} in pdm.lock')
        source_fields = ('path', 'url', 'git', 'hg', 'svn', 'bzr', 'revision', 'ref', 'subdirectory')
        source = {k: entry[k] for k in source_fields if k in entry}
        marker = _lock_marker(parse_marker(entry.get('marker', '')))
        if version not in versions:
            purl = None if source else PackageURL(type=PurlTypePypi, name=name, version=version)
            component = Component(name=name, version=version, bom_ref=f'{name}@{version}', purl=purl)
            versions[version] = _Distribution(component, source, marker)
        dist = versions[version]
        if dist.source != source:
            raise ValueError(f'Conflicting sources for {name} {version} in pdm.lock')
        dist.marker |= marker
        dist.component.external_references.update(_distribution_refs(entry))
        if entry.get('summary'):
            dist.component.description = min(dist.component.description or entry['summary'], entry['summary'])
        return dist

    def _resolve(self, entry: dict[str, Any], by_name: dict[str, dict[str, _Distribution]],
                 overrides: dict[str, str], excludes: set[str], environment: BaseMarker) -> Iterator[Component]:
        parent = environment & _lock_marker(parse_marker(entry.get('marker', '')))
        extras = set(entry.get('extras', ()))
        for line in entry.get('dependencies', ()):
            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                raise ValueError('Invalid PDM dependency declaration') from None
            name = normalize_packagename(requirement.name)
            if name in excludes:
                continue
            condition = parent
            if requirement.marker is not None:
                condition &= _lock_marker(parse_marker(str(requirement.marker)), extras)
            if condition.is_empty():
                continue
            constraint = _override(name, overrides[name]) if name in overrides else requirement
            found = False
            for version, candidate in by_name.get(name, {}).items():
                if (condition & candidate.marker).is_empty():
                    continue
                if _matches(constraint, version, candidate):
                    found = True
                    yield candidate.component
            if not found and requirement.marker is None:
                raise ValueError(f'No matching production package for {name} in pdm.lock')


def _override(name: str, value: str) -> Requirement:
    if '://' in value:
        value = f' @ {value}'
    elif value and value[0].isdigit():
        value = f'=={value}'
    try:
        return Requirement(name + value)
    except InvalidRequirement:
        raise ValueError(f'Invalid PDM override for {name}') from None


def _matches(req: Requirement, version: str, candidate: _Distribution) -> bool:
    if not req.url:
        return req.specifier.contains(version, prereleases=True)

    source = candidate.source
    url = redact_auth_from_url(req.url).split('#', 1)[0]
    if 'path' in source and url.startswith('file:'):
        # PDM stores project-relative paths as file URLs in pyproject.toml.
        path = unquote(urlsplit(url).path).removeprefix('/${PROJECT_ROOT}/')
        return normpath(path) == normpath(source['path'].replace('\\', '/'))
    vcs, sep, location = url.partition('+')
    if sep and vcs in ('git', 'hg', 'svn', 'bzr'):
        # The revision follows the path, never the authority's user name.
        parts = urlsplit(location)
        path, _, ref = parts.path.partition('@')
        repo = parts._replace(path=path).geturl()
        if repo != redact_auth_from_url(source.get(vcs, '')):
            return False
        return not ref or ref in (source.get('ref'), source.get('revision'))
    return url == redact_auth_from_url(source.get('url', ''))
