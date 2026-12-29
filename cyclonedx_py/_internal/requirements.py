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
from collections.abc import Generator, Iterable
from functools import reduce
from itertools import chain
from os import getcwd, unlink
from os.path import abspath, basename, dirname, isdir, isfile, join
from re import fullmatch as re_fullmatch
from textwrap import dedent
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import unquote, urlsplit

from cyclonedx.exception.model import InvalidUriException, UnknownHashTypeException
from cyclonedx.model import ExternalReference, ExternalReferenceType, HashType, Property, XsUri
from cyclonedx.model.component import Component, ComponentType
from packageurl import PackageURL
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from pip_requirements_parser import RequirementsFile  # type:ignore[import-untyped]

from . import BomBuilder, PropertyName, PurlTypePypi
from .cli_common import add_argument_mc_type, add_argument_pyproject
from .utils.cdx import make_bom
from .utils.io import io2file
from .utils.packaging import normalize_packagename
from .utils.pyproject import pyproject_file2component
from .utils.secret import redact_auth_from_url
from .utils.toml import toml_loads

if TYPE_CHECKING:  # pragma: no cover
    from logging import Logger

    from cyclonedx.model.bom import Bom
    from pip_requirements_parser import InstallRequirement


class RequirementsBB(BomBuilder):

    @staticmethod
    def make_argument_parser(**kwargs: Any) -> 'ArgumentParser':
        p = ArgumentParser(
            description=dedent("""\
                Build an SBOM from Pip requirements.

                The options and switches mimic the respective ones from Pip CLI.
                """),
            epilog=dedent("""\
                Example Usage:
                  • Build an SBOM from a requirements file:
                      $ %(prog)s requirements-prod.txt
                  • Merge multiple files and build an SBOM from it:
                      $ cat requirements/*.txt | %(prog)s -
                  • Build an inventory for all installed packages:
                      $ python -m pip freeze --all | %(prog)s -
                  • Build an inventory for all installed packages in a conda environment:
                      $ conda run python -m pip freeze --all | %(prog)s -
                  • Build an inventory for installed packages in a Python (virtual) environment:
                      $ .../.venv/bin/python -m pip freeze --all --local --require-virtualenv | \\
                        %(prog)s -
                  • Build an inventory from an unfrozen manifest:
                      $ python -m pip install -r dependencies.txt && \\
                        python -m pip freeze | %(prog)s -
               """),
            **kwargs)
        # the options and switches SHALL mimic the ones from Pip
        p.add_argument('-i', '--index-url',
                       metavar='<url>',
                       help='Base URL of the Python Package Index. '
                            'This should point to a repository compliant with PEP 503 (the simple repository API) '
                            'or a local directory laid out in the same format.'
                            ' (default: %(default)s)',
                       dest='index_url',
                       default='https://pypi.org/simple')
        p.add_argument('--extra-index-url',
                       metavar='<url>',
                       help='Extra URLs of package indexes to use in addition to --index-url. '
                            'Should follow the same rules as --index-url',
                       action='append',
                       dest='extra_index_urls',
                       default=[])
        add_argument_pyproject(p)
        add_argument_mc_type(p)
        p.add_argument('requirements_file',
                       metavar='<requirements-file>',
                       help='Path to requirements file. May be set to "-" to read from <stdin>.'
                            ' (default: %(default)r in current working directory)',
                       nargs=OPTIONAL,
                       default='requirements.txt')
        return p

    def __init__(self, *,
                 logger: 'Logger',
                 index_url: str,
                 extra_index_urls: Iterable[str],
                 **__: Any) -> None:
        self._logger = logger
        self._index_url = index_url
        self._extra_index_urls = tuple(extra_index_urls)

    def __call__(self, *,  # type:ignore[override]
                 requirements_file: str,
                 pyproject_file: Optional[str],
                 mc_type: 'ComponentType',
                 **__: Any) -> 'Bom':
        if pyproject_file is None:
            rc = None
        else:
            rc = pyproject_file2component(pyproject_file, ctype=mc_type,
                                          gather_license_texts=False, logger=self._logger)
            rc.bom_ref.value = 'root-component'

        if requirements_file == '-':
            from sys import stdin  # late bind, to allow patching
            rt = io2file(stdin.buffer)
            try:
                rf = RequirementsFile.from_file(rt, include_nested=False)
            finally:
                unlink(rt)
            del rt, stdin
            base_dir = getcwd()
        else:
            rf = RequirementsFile.from_file(requirements_file, include_nested=True)
            base_dir = dirname(abspath(requirements_file))

        return self._make_bom(rc, rf, base_dir)

    def _make_bom(self, root_c: Optional['Component'], rf: 'RequirementsFile', base_dir: str) -> 'Bom':
        bom = make_bom()
        bom.metadata.component = root_c
        self._logger.debug('root-component: %r', root_c)
        self._add_components(bom, rf, base_dir)

        return bom

    def _add_components(self, bom: 'Bom', rf: 'RequirementsFile', base_dir: str) -> None:
        index_url = redact_auth_from_url(reduce(
            lambda c, i: i.options.get('index_url') or c, rf.options, self._index_url
        ).rstrip('/'))
        extra_index_urls = frozenset(map(
            lambda u: redact_auth_from_url(u.rstrip('/')),
            chain(self._extra_index_urls, chain.from_iterable(
                i.options['extra_index_urls'] for i in rf.options if 'extra_index_urls' in i.options
            ))
        ))
        self._logger.debug('index_url = %r', index_url)
        self._logger.debug('extra_index_urls = %r', extra_index_urls)

        for requirement in rf.requirements:
            component = self._make_component(requirement, index_url, extra_index_urls, base_dir)
            self._logger.info('add component for line %r', requirement.line)
            self._logger.debug('add component: %r', component)
            if not component.version and not requirement.is_url:
                self._logger.warning('component has no pinned version: %r', component)
            bom.components.add(component)

    def __hashes4req(self, req: 'InstallRequirement') -> Generator['HashType', None, None]:
        for hash in req.hash_options:
            try:
                yield HashType.from_composite_str(hash)
            except UnknownHashTypeException as error:
                self._logger.debug('skipping hash %s', hash, exc_info=error)
                del error

    @staticmethod
    def __archive_name_version(url: str) -> Optional[tuple[str, str]]:
        # Infer name/version from a wheel/sdist filename, e.g. a PEP 508
        # direct reference `pkg @ https://.../pkg-1.2-py3-none-any.whl`,
        # which carries no `==` pin for `get_pinned_version` to return.
        filename = unquote(urlsplit(url).path.rsplit('/', 1)[-1])
        try:
            if filename.endswith('.whl'):
                dist_name, dist_version, _, _ = parse_wheel_filename(filename)
            elif filename.endswith(('.tar.gz', '.zip')):
                dist_name, dist_version = parse_sdist_filename(filename)
            else:
                return None
        except (InvalidSdistFilename, InvalidWheelFilename, ValueError):
            return None
        return dist_name, str(dist_version)

    @staticmethod
    def __vcs_requested_revision(url: str) -> Optional[str]:
        # pip VCS syntax: `<vcs>+<transport>://<host>/<path>@<revision>#<fragment>`
        # The revision follows the first `@` in the path; any `@` in the
        # authority (e.g. `git+ssh://git@github.com/...`) is not part of it.
        # Revisions may contain slashes, e.g. `@releases/tag/v3.7.1`.
        path = urlsplit(url).path
        if '@' not in path:
            return None
        revision = unquote(path.partition('@')[2]).strip('/')
        return revision or None

    @staticmethod
    def __local_pyproject_file(req: 'InstallRequirement', base_dir: str) -> Optional[str]:
        if not req.link:
            return None
        local_path = unquote(urlsplit(req.link.url).path or req.link.url)
        if not local_path.startswith('/'):
            local_path = join(base_dir, local_path)
        if isdir(local_path):
            pyproject_file = join(local_path, 'pyproject.toml')
        elif basename(local_path) == 'pyproject.toml':
            pyproject_file = local_path
        else:
            return None
        return pyproject_file if isfile(pyproject_file) else None

    def __read_pyproject_name_version(self, pyproject_file: str) -> tuple[Optional[str], Optional[str]]:
        try:
            with open(pyproject_file, encoding='utf8', errors='replace') as pyproject_fh:
                data = toml_loads(pyproject_fh.read())
        except (OSError, ValueError) as error:
            self._logger.debug('failed reading local pyproject: %s', pyproject_file, exc_info=error)
            del error
            return None, None
        for table in (data.get('project'), data.get('tool', {}).get('poetry')):
            if isinstance(table, dict) and isinstance(table.get('name'), str):
                table_version = table.get('version')
                return table['name'], table_version if isinstance(table_version, str) else None
        return None, None

    def __local_pyproject_name_version(self, req: 'InstallRequirement',
                                       base_dir: str) -> tuple[Optional[str], Optional[str]]:
        # Editable/local directory requirements may carry no name at all
        # (e.g. `-e ./src/backend/base` as exported by uv). Read the
        # package metadata from the local pyproject.toml when readable.
        pyproject_file = self.__local_pyproject_file(req, base_dir)
        if pyproject_file is None:
            return None, None
        return self.__read_pyproject_name_version(pyproject_file)

    def __vcs_properties(self, req: 'InstallRequirement') -> list[Property]:
        # A VCS revision is not a package version, so do not emit it as
        # Component.version. Preserve it the same way the environment
        # and poetry builders do: requested revision property, plus a
        # commit-id property when the revision is a pinned commit.
        # The PURL `vcs_url` qualifier already carries `@<revision>`.
        if not (req.is_vcs_url and req.link):
            return []
        revision = self.__vcs_requested_revision(req.link.url)
        if not revision:
            return []
        properties = [Property(
            name=PropertyName.PythonPackageSourceVcsRequestedRevision.value,
            value=revision)]
        if re_fullmatch(r'[0-9a-fA-F]{7,64}', revision):
            properties.append(Property(
                name=PropertyName.PythonPackageSourceVcsCommitId.value,
                value=revision))
        return properties

    def __archive_resolved_name_version(self, req: 'InstallRequirement',
                                        name: Optional[str],
                                        version: Optional[str]) -> tuple[Optional[str], Optional[str]]:
        if req.is_vcs_url or version is not None or not req.link:
            return name, version
        archive = self.__archive_name_version(req.link.url)
        if archive is None:
            return name, version
        archive_name, archive_version = archive
        # Only trust the filename version when it belongs to the
        # named requirement; a mismatch stays unversioned rather
        # than assigning a potentially incorrect SBOM version.
        if name is not None and canonicalize_name(name) != canonicalize_name(archive_name):
            return name, version
        return name or archive_name, archive_version

    def __resolve_name_version(self, req: 'InstallRequirement', is_local: bool,
                               base_dir: str) -> tuple[Optional[str], Optional[str], list[Property]]:
        name = req.name
        version = req.get_pinned_version or None
        properties = self.__vcs_properties(req)
        name, version = self.__archive_resolved_name_version(req, name, version)

        if name is None and is_local:
            name, local_version = self.__local_pyproject_name_version(req, base_dir)
            version = version or local_version
        if req.is_editable:
            properties.append(Property(
                name=PropertyName.PythonPackageSourceLocalEditable.value,
                value='true'))
        if name is None:
            self._logger.warning(
                'could not determine package name for requirements line %s: %r',
                req.line_number, redact_auth_from_url(req.line))
        return name, version, properties

    @staticmethod
    def __url_external_reference(req: 'InstallRequirement', hashes: list['HashType'],
                                 purl_qualifiers: dict[str, str]) -> 'ExternalReference':
        # see https://github.com/package-url/purl-spec/blob/master/PURL-SPECIFICATION.rst
        if '://files.pythonhosted.org/' not in req.link.url:
            # skip PURL bloat, do not add implicit information
            purl_qualifiers['vcs_url' if req.is_vcs_url else 'download_url'] = redact_auth_from_url(
                req.link.url)
        return ExternalReference(
            comment='explicit dist url',
            type=ExternalReferenceType.VCS if req.is_vcs_url else ExternalReferenceType.DISTRIBUTION,
            url=XsUri(redact_auth_from_url(req.link.url)),
            hashes=hashes)

    def __index_external_references(self, name: Optional[str], hashes: list['HashType'],
                                    index_url: str,
                                    extra_index_urls: frozenset[str]) -> Generator['ExternalReference', None, None]:
        # url based on https://warehouse.pypa.io/api-reference/legacy.html
        # PEP 503 requires clients to request the normalized project name
        # see https://packaging.python.org/en/latest/specifications/simple-repository-api/#project-detail
        name_normalized = normalize_packagename(name) if name else name
        yield ExternalReference(
            comment='implicit dist url',
            type=ExternalReferenceType.DISTRIBUTION,
            url=XsUri(f'{index_url or self._index_url}/{name_normalized}/'),
            hashes=hashes)
        for eiurl in extra_index_urls:
            yield ExternalReference(
                comment='implicit dist extra-url',
                type=ExternalReferenceType.DISTRIBUTION,
                url=XsUri(f'{eiurl}/{name_normalized}/'),
                hashes=hashes)

    def __external_references(self, req: 'InstallRequirement', is_local: bool,
                              name: Optional[str], hashes: list['HashType'],
                              index_url: str,
                              extra_index_urls: frozenset[str]) -> tuple[list['ExternalReference'], dict[str, str]]:
        external_references: list[ExternalReference] = []
        purl_qualifiers: dict[str, str] = {}
        try:
            if is_local:
                external_references.append(ExternalReference(
                    comment='explicit local path',
                    type=ExternalReferenceType.OTHER,
                    url=XsUri(req.link.url),
                    hashes=hashes))
            elif req.is_url:
                external_references.append(self.__url_external_reference(req, hashes, purl_qualifiers))
            else:
                external_references.extend(self.__index_external_references(
                    name, hashes, index_url, extra_index_urls))
        except InvalidUriException as error:
            self._logger.debug('failed ExternalReference/url URL for: %s', req.line, exc_info=error)
            del error
        return external_references, purl_qualifiers

    def _make_component(self, req: 'InstallRequirement',
                        index_url: str, extra_index_urls: frozenset[str], base_dir: str) -> 'Component':
        hashes = list(self.__hashes4req(req))
        properties = [Property(
            name=PropertyName.PythonPackageExtra.value,
            value=normalize_packagename(extra)
        ) for extra in req.extras]

        # workaround for https://github.com/nexB/pip-requirements-parser/issues/24
        is_local = req.is_local_path and (not req.link or req.link.scheme in ['', 'file'])

        name, version, resolved_properties = self.__resolve_name_version(req, is_local, base_dir)
        properties.extend(resolved_properties)
        external_references, purl_qualifiers = self.__external_references(
            req, is_local, name, hashes, index_url, extra_index_urls)

        return Component(
            bom_ref=f'requirements-L{req.line_number}',
            description=f'requirements line {req.line_number}: {redact_auth_from_url(req.line)}',
            type=ComponentType.LIBRARY,
            name=name or 'unknown',
            version=version,
            purl=PackageURL(
                type=PurlTypePypi,
                name=name,
                version=version,
                qualifiers=purl_qualifiers
            ) if not is_local and name else None,
            external_references=external_references,
            properties=properties
        )
