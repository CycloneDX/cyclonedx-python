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
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from os.path import abspath, join
from pathlib import PureWindowsPath
from posixpath import normpath
from re import findall, fullmatch
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit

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
from dep_logic.markers.single import EqualityMarkerUnion, InequalityMultiMarker
from dep_logic.tags import EnvSpec
from dep_logic.utils import dnf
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
    if not isinstance(version, str) or not fullmatch(r'4\.(?:[3-9]|[1-9]\d+)(?:\.\d+)?', version):
        raise ValueError('Expected metadata.lock_version in the PDM 4.x series starting at 4.3')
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
    return _lock_marker(marker)


def _environments(requires_python: str, targets: list[dict[str, str]]) -> list[BaseMarker]:
    project = _python_marker(requires_python)
    environments = [project & _target_marker(target) for target in targets] if targets else [project]
    compatible = [env for env in environments if not env.is_empty()]
    if not compatible:
        raise ValueError('No pdm.lock target is compatible with the project Python requirement')
    return compatible


def _lock_marker(marker: BaseMarker, extra: str = '', context: Optional[BaseMarker] = None) -> BaseMarker:
    # Compare aliases on the same axis, without evaluating against the host.
    if isinstance(marker, (MarkerUnion, MultiMarker)):
        return marker.of(*(_lock_marker(part, extra, context) for part in marker.markers))
    if not marker.only('extra').is_any():
        return AnyMarker() if marker.evaluate({'extra': extra}) else EmptyMarker()
    if getattr(marker, 'name', None) not in _ENV_NAMES:
        return marker
    if isinstance(marker, (EqualityMarkerUnion, InequalityMultiMarker)):
        return _membership(marker.name, marker.values, isinstance(marker, EqualityMarkerUnion))
    if isinstance(marker, MarkerExpression):
        if marker.op in ('==', '!='):
            return _platform_marker(marker.name, marker.op, marker.value)
        if marker.op in ('in', 'not in'):
            return _membership(marker.name, _members(marker, context), marker.op == 'in')
    return marker


_ENV_NAMES = {
    'sys_platform': ('win32', 'linux', 'darwin', 'freebsd', 'cygwin', 'aix', 'emscripten', 'wasi', 'android'),
    'platform_system': ('Windows', 'Linux', 'Darwin', 'FreeBSD', 'AIX', 'Android'),
    'os_name': ('nt', 'posix'),
    'platform_python_implementation': ('CPython', 'PyPy', 'Jython', 'IronPython'),
    'implementation_name': ('cpython', 'pypy', 'jython', 'ironpython'),
}


def _members(marker: MarkerExpression, context: Optional[BaseMarker]) -> Iterable[str]:
    # PEP 508 uses substring tests, including 'win' in sys_platform.
    known = _ENV_NAMES[marker.name]
    if marker.reversed:
        # The parent can specify a release-qualified platform, e.g. freebsd14.
        axis = context.only(marker.name) if context is not None else None
        if isinstance(axis, MarkerExpression) and axis.op == '==':
            return (axis.value,) if marker.value in axis.value else ()
        if isinstance(axis, EqualityMarkerUnion):
            return (v for v in axis.values if marker.value in v)
        return (v for v in known if marker.value in v)
    # An explicit literal can include platforms not known to the builder.
    candidates = dict.fromkeys((*known, *findall(r'[\w.-]+', marker.value)))
    return (v for v in candidates if v in marker.value)


def _membership(name: str, values: Iterable[str], positive: bool) -> BaseMarker:
    combine = MarkerUnion.of if positive else MultiMarker.of
    op = '==' if positive else '!='
    return combine(*(_platform_marker(name, op, value) for value in values if value))


def _platform_marker(name: str, op: str, value: str) -> BaseMarker:
    if name == 'platform_system' and value in ('Windows', 'Linux', 'Darwin', 'Android', 'AIX'):
        value = 'win32' if value == 'Windows' else value.lower()
        name = 'sys_platform'
    elif name == 'os_name' and value in ('nt', 'posix'):
        if value == 'posix':
            op = '!=' if op == '==' else '=='
        name, value = 'sys_platform', 'win32'
    elif name == 'platform_python_implementation' and value in _ENV_NAMES[name]:
        name, value = 'implementation_name', value.lower()
    result = MarkerExpression(name, op, value)
    # sys.platform can carry an OS release (e.g. freebsd14), while
    # platform.system() identifies the family across releases.
    if (name, op) == ('sys_platform', '==') and fullmatch(r'freebsd\d*', value):
        return result & MarkerExpression('platform_system', '==', 'FreeBSD')
    if (name, op, value) == ('platform_system', '==', 'FreeBSD'):
        others = (v for v in _ENV_NAMES['sys_platform'] if v != 'freebsd')
        return result & _membership('sys_platform', others, False)
    return result


@dataclass(eq=False)
class _Package:
    component: Component
    entry: dict[str, Any]
    marker: BaseMarker
    extras: frozenset[str]


_VCS = ('git', 'hg', 'svn', 'bzr')


def _public_url(url: str, *, metadata: bool = False) -> str:
    parsed = urlsplit(redact_auth_from_url(url))
    scheme = parsed.scheme.split('+')[-1]
    if not parsed.hostname or scheme not in ('http', 'https', 'ssh', 'git', 'ftp'):
        return ''
    # Keep public version selectors, not arbitrary query data (e.g. signed URLs).
    selectors = [(key, value) for key, value in parse_qsl(parsed.query)
                 if key in ('v', 'version', 'lang') and fullmatch(r'[\w.-]+', value)]
    fragment = parsed.fragment if metadata and fullmatch(r'[\w./:+ -]+', unquote(parsed.fragment)) else ''
    return parsed._replace(netloc=parsed.netloc.rsplit('@', 1)[-1], query=urlencode(selectors),
                           fragment=fragment).geturl()


def _purl(name: str, version: str, source: dict[str, str]) -> Optional[PackageURL]:
    if 'path' in source:
        return None
    qualifiers = {}
    for vcs in _VCS:
        if vcs in source:
            repo = _public_url(source[vcs])
            if not repo:
                return None
            revision = source.get('revision') or source.get('ref')
            qualifiers['vcs_url'] = f'{vcs}+{repo}' + (f'@{revision}' if revision else '')
    if 'url' in source:
        url = _public_url(source['url'])
        if not url:
            return None
        qualifiers['download_url'] = url
    return PackageURL(type=PurlTypePypi, name=name, version=version, qualifiers=qualifiers,
                      subpath=source.get('subdirectory'))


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
                            if (safe := _public_url(url, metadata=True))}
        root = pyproject2component({'project': metadata}, ctype=mc_type, fpath=project_path,
                                   gather_license_texts=False, logger=self._logger)
        root.bom_ref.value = root.name
        bom.metadata.component = root
        resolution = project.get('tool', {}).get('pdm', {}).get('resolution', {})
        overrides = {normalize_packagename(k): v for k, v in resolution.get('overrides', {}).items()}
        excludes = {normalize_packagename(name) for name in resolution.get('excludes', ())}
        targets = lock.get('metadata', {}).get('targets', [])
        environments = _environments(metadata.get('requires-python', ''), targets)
        environment = MarkerUnion.of(*environments)
        packages = _index(lock, excludes, environment)
        # Keep paths separate until they reach the same lock record. A package
        # shared with dev can have a broader marker than its production paths.
        start = _Package(root, metadata, environment, frozenset())
        pending = deque((start, env, frozenset({start})) for env in environments)
        reached: dict[_Package, set[BaseMarker]] = defaultdict(set)
        graph = {root.bom_ref: Dependency(root.bom_ref)}
        while pending:
            parent, condition, ancestors = pending.popleft()
            for child, path in _resolve(parent, condition, packages, overrides, excludes, project_directory):
                target = child.component
                if target is not parent.component:
                    graph[parent.component.bom_ref].dependencies.add(Dependency(target.bom_ref))
                graph.setdefault(target.bom_ref, Dependency(target.bom_ref))
                # Following a cycle can only narrow a path. Keep the back
                # edge but don't re-expand it or repeatedly union markers.
                if child not in ancestors and path not in reached[child]:
                    reached[child].add(path)
                    pending.append((child, path, ancestors | {child}))
        bom.components.update(_components(reached))
        bom.dependencies.update(graph.values())
        return bom


def _components(packages: Iterable[_Package]) -> list[Component]:
    # Multiple records can share a component. Merge only reachable metadata
    # before adding the components to the BOM's sorted set.
    components = []
    for package in packages:
        component = package.component
        component.external_references.update(_distribution_refs(package.entry))
        if summary := package.entry.get('summary'):
            component.description = min(component.description or summary, summary)
        components.append(component)
    return components


def _index(lock: dict[str, Any], excludes: set[str], environment: BaseMarker) -> dict[str, list[_Package]]:
    packages: dict[str, list[_Package]] = defaultdict(list)
    components: dict[tuple[str, str], dict[tuple[tuple[str, str], ...], Component]] = defaultdict(dict)
    for entry in _production_packages(lock):
        name = normalize_packagename(entry['name'])
        if name in excludes:
            continue
        # A record can restrict Python independently of its resolution marker.
        # Filter before merging artifacts and carry both constraints into each path.
        marker = _lock_marker(parse_marker(entry.get('marker', '')))
        marker &= _python_marker(entry.get('requires_python', ''))
        if (environment & marker).is_empty():
            continue
        version = entry.get('version')
        if not isinstance(version, str) or not version:
            raise ValueError(f'Missing version for {name} in pdm.lock')
        fields = ('path', 'url', *_VCS, 'revision', 'ref', 'subdirectory')
        source = {k: entry[k] for k in fields if k in entry}
        sources = components[name, version]
        key = tuple(source.items())
        if key not in sources:
            ref = f'{name}@{version}' + (f'#{len(sources)}' if sources else '')
            sources[key] = Component(name=name, version=version, bom_ref=ref, purl=_purl(name, version, source))
        component = sources[key]
        extras = frozenset(map(normalize_packagename, entry.get('extras', ())))
        packages[name].append(_Package(component, entry, marker, extras))
    return packages


def _requirements(parent: _Package, condition: BaseMarker,
                  excludes: set[str]) -> Iterator[tuple[Requirement, BaseMarker]]:
    for line in parent.entry.get('dependencies', ()):
        try:
            requirement = Requirement(line.replace('{root:uri}', 'file:///${PROJECT_ROOT}'))
        except InvalidRequirement:
            raise ValueError('Invalid PDM dependency declaration') from None
        name = normalize_packagename(requirement.name)
        if name in excludes:
            continue
        active = condition
        if requirement.marker is not None:
            marker = parse_marker(str(requirement.marker))
            applies = MarkerUnion.of(*(_lock_marker(marker, extra, condition) for extra in parent.extras or ('',)))
            active &= applies
        if not active.is_empty():
            yield requirement, active


# dep-logic versions supporting Python 3.9 do not implement marker inversion.
_NEGATION = {'==': '!=', '!=': '==', '<': '>=', '<=': '>', '>': '<=', '>=': '<',
             'in': 'not in', 'not in': 'in'}


def _negate(marker: BaseMarker) -> BaseMarker:
    if marker.is_any():
        return EmptyMarker()
    if marker.is_empty():
        return AnyMarker()
    if isinstance(marker, (MarkerUnion, MultiMarker)):
        combine = MultiMarker.of if isinstance(marker, MarkerUnion) else MarkerUnion.of
        return combine(*(_negate(part) for part in marker.markers))
    if isinstance(marker, EqualityMarkerUnion):
        return InequalityMultiMarker(marker.name, marker.values)
    if isinstance(marker, InequalityMultiMarker):
        return EqualityMarkerUnion(marker.name, marker.values)
    if isinstance(marker, MarkerExpression):
        if marker.op == '~=':
            prefix = marker.value.rsplit('.', 1)[0]
            return MarkerExpression(marker.name, '<', marker.value) | MarkerExpression(marker.name, '!=', prefix + '.*')
        if marker.op in _NEGATION:
            return MarkerExpression(marker.name, _NEGATION[marker.op], marker.value, marker.reversed)
    raise ValueError(f'Unsupported lock marker: {marker}')


def _resolve(parent: _Package, condition: BaseMarker, packages: dict[str, list[_Package]],
             overrides: dict[str, str], excludes: set[str], directory: str) -> Iterator[tuple[_Package, BaseMarker]]:
    requests = list(_requirements(parent, condition, excludes))
    for requirement, active in requests:
        name = normalize_packagename(requirement.name)
        constraint = _override(name, overrides[name]) if name in overrides else requirement
        requested = set(map(normalize_packagename, requirement.extras))
        coverage: dict[str, BaseMarker] = {key: EmptyMarker() for key in requested or {''}}
        for candidate in packages.get(name, ()):
            # PDM's extra record depends on its pinned base. Following that
            # edge avoids also selecting unrelated versions of the base.
            if (candidate.extras or requested) and candidate.extras.isdisjoint(requested):
                continue
            eligible = candidate.marker
            # A combined extras record is usable only where all its extras
            # are requested, even when the requests have different markers.
            for extra in candidate.extras - requested:
                eligible &= _requested_extra(extra, candidate, requests, overrides, directory)
            path = active & eligible
            if path.is_empty() or not _matches(constraint, candidate.entry, directory):
                continue
            for key in candidate.extras or {''}:
                if key in coverage:
                    coverage[key] |= eligible
            yield candidate, path
        _check_coverage(name, active, coverage)


def _requested_extra(extra: str, package: _Package, requests: list[tuple[Requirement, BaseMarker]],
                     overrides: dict[str, str], directory: str) -> BaseMarker:
    name = package.component.name
    conditions = []
    for req, active in requests:
        if normalize_packagename(req.name) != name or extra not in map(normalize_packagename, req.extras):
            continue
        if name in overrides or _matches(req, package.entry, directory):
            conditions.append(active)
    return MarkerUnion.of(*conditions) if conditions else EmptyMarker()


def _check_coverage(name: str, active: BaseMarker, coverage: dict[str, BaseMarker]) -> None:
    # Treat alternatives separately: an unconstrained branch must not
    # erase the platform restriction of another branch.
    alternatives = dnf(active)
    for branch in alternatives.markers if isinstance(alternatives, MarkerUnion) else (alternatives,):
        for extra, available in coverage.items():
            if branch.only('sys_platform').is_any() and not available.is_empty():
                available = available.exclude('sys_platform')
            if not (branch & _negate(available)).is_empty():
                suffix = f'[{extra}]' if extra else ''
                raise ValueError(f'No matching production package for {name}{suffix} in pdm.lock')


def _override(name: str, value: str) -> Requirement:
    if '://' in value:
        value = f' @ {value}'
    elif value and value[0].isdigit():
        value = f'=={value}'
    try:
        return Requirement(name + value)
    except InvalidRequirement:
        raise ValueError(f'Invalid PDM override for {name}') from None


def _local_path(path: str, directory: str) -> str:
    path = path.replace('\\', '/')
    if path.startswith('file:'):
        parts = urlsplit(path)
        path = unquote(parts.path)
        if parts.netloc and parts.netloc.lower() != 'localhost':
            path = f'//{parts.netloc}{path}'
        elif path.startswith('/${PROJECT_ROOT}/'):
            path = path[len('/${PROJECT_ROOT}/'):]
        elif len(path) > 2 and path[0] == '/' and path[2] == ':':
            path = path[1:]
    if not path.startswith('/') and not PureWindowsPath(path).drive:
        path = abspath(directory).replace('\\', '/') + '/' + path
    path = normpath(path)
    return path.casefold() if PureWindowsPath(path).drive else path


def _matches(req: Requirement, source: dict[str, Any], directory: str) -> bool:
    if not req.url:
        return req.specifier.contains(source['version'], prereleases=True)

    url, _, fragment = redact_auth_from_url(req.url).partition('#')
    if parse_qs(fragment).get('subdirectory', [''])[0] != source.get('subdirectory', ''):
        return False
    if 'path' in source and url.startswith('file:'):
        return _local_path(url, directory) == _local_path(source['path'], directory)
    vcs, sep, location = url.partition('+')
    if sep and vcs in _VCS:
        repo = redact_auth_from_url(source.get(vcs, '')).split('#', 1)[0]
        if location == repo:
            return True
        parts = urlsplit(location)
        path, at, ref = parts.path.rpartition('@')
        if not at or parts._replace(path=path).geturl() != repo:
            return False
        return ref in (source.get('ref'), source.get('revision'))
    return url == redact_auth_from_url(source.get('url', '')).split('#', 1)[0]
