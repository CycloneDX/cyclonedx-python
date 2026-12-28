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
from collections.abc import Iterable
from importlib.metadata import distributions
from json import JSONDecodeError, loads as json_loads
from os import getcwd, name as os_name
from os.path import exists, isdir, join
from platform import python_version
from subprocess import run  # nosec
from sys import executable, path as sys_path
from textwrap import dedent
from typing import TYPE_CHECKING, Any, Optional

from cyclonedx.factory.license import LicenseFactory
from cyclonedx.model import Property
from cyclonedx.model.component import Component, ComponentType
from packageurl import PackageURL
from packaging.requirements import Requirement

from . import BomBuilder, PropertyName, PurlTypePypi
from .cli_common import add_argument_mc_type, add_argument_pyproject
from .utils.authors import add_metadata_authors
from .utils.cdx import licenses_fixup, make_bom
from .utils.packaging import metadata2extrefs, metadata2licenses, normalize_packagename
from .utils.pep610 import PackageSourceArchive, PackageSourceVcs, packagesource2extref, packagesource4dist
from .utils.pep639 import dist2licenses_from_files as pep639_dist2licenses_from_files
from .utils.pyproject import pyproject2component, pyproject2dependencies, pyproject_load

if TYPE_CHECKING:  # pragma: no cover
    from logging import Logger

    from cyclonedx.model.bom import Bom
    from cyclonedx.schema import SchemaVersion

    from .utils.pep610 import PackageSource

    T_AllComponents = dict[str, tuple['Component', Iterable[Requirement]]]


class EnvironmentBB(BomBuilder):

    @staticmethod
    def make_argument_parser(**kwargs: Any) -> 'ArgumentParser':
        p = ArgumentParser(
            description='Build an SBOM from Python (virtual) environment',
            **kwargs)
        if os_name == 'nt':
            p.epilog = dedent("""\
               Example Usage:
                 • Build an SBOM from python environment:
                     > %(prog)s
                 • Build an SBOM from a Python (virtual) environment:
                     > %(prog)s "...\\some\\path\\bin\\python.exe"
                     > %(prog)s "...\\some\\path\\.venv"
                     > %(prog)s "$env:VIRTUAL_ENV"
                     > %(prog)s %%VIRTUAL_ENV%%
                 • Build an SBOM from specific Python environment:
                     > where.exe python3.9.exe
                     > %(prog)s "%%path-to-specific-python%%"
                 • Build an SBOM from conda Python environment:
                     > conda.exe run where.exe python
                     > %(prog)s "%%path-to-conda-python%%"
                 • Build an SBOM from Pipenv environment:
                     > pipenv.exe --py
                     > pipenv.exe --venv
                     > %(prog)s "%%path-to-pipenv-python%%"
                 • Build an SBOM from Poetry environment:
                     > poetry.exe env info --executable
                     > %(prog)s "%%path-to-poetry-python%%"
                 • Build an SBOM from PDM environment:
                     > pdm.exe info --python
                     > %(prog)s "%%path-to-pdm-python%%"
                 • Build an SBOM from uv environment:
                     > uv.exe python find
                     > %(prog)s "%%path-to-uv-python%%"
               """)
        else:  # if os_name == 'posix':
            p.epilog = dedent("""\
               Example Usage:
                 • Build an SBOM from python environment:
                     $ %(prog)s
                 • Build an SBOM from a Python (virtual) environment:
                     $ %(prog)s '.../some/path/bin/python'
                     $ %(prog)s '.../some/path/.venv'
                     $ %(prog)s "$VIRTUAL_ENV"
                 • Build an SBOM from specific Python environment:
                     $ %(prog)s "$(which python3.9)"
                 • Build an SBOM from conda Python environment:
                     $ %(prog)s "$(conda run which python)"
                 • Build an SBOM from Pipenv environment:
                     $ %(prog)s "$(pipenv --py)"
                     $ %(prog)s "$(pipenv --venv)"
                 • Build an SBOM from Poetry environment:
                     $ %(prog)s "$(poetry env info --executable)"
                 • Build an SBOM from PDM environment:
                     $ %(prog)s "$(pdm info --python)"
                 • Build an SBOM from uv environment:
                     $ %(prog)s "$(uv python find)"
               """)
        p.add_argument('-S',  # mimic `python -S`
                       action='store_false',
                       dest='import_site',
                       help='Do not implicitly import site during Python path detection.\n'
                            'Prevents evaluation of `*.pth` files, but may lead to incomplete component detection.\n'
                            'Without a target `<python>`, the current interpreter is probed this way.')
        p.add_argument('-E',  # mimic `python -E`
                       action='store_false',
                       dest='honor_py_env_vars',
                       help='Run the target interpreter with `-E` (ignore PYTHON* environment\n'
                            'variables such as PYTHONPATH) when detecting its path.\n'
                            'Without a target `<python>`, the current interpreter is probed this way.\n'
                            'Interpreters that require PYTHONHOME to start may fail with this flag.')
        p.add_argument('--gather-license-texts',
                       action='store_true',
                       dest='gather_license_texts',
                       help='Enable license text gathering.')
        p.add_argument('--add-python-runtime',
                       action='store_true',
                       dest='add_python_runtime',
                       help='Add the Python runtime of the analyzed environment as an external component.\n'
                            'The `isExternal` marker is only available in CycloneDX 1.7 and later.')
        add_argument_pyproject(p)
        add_argument_mc_type(p)
        # TODO possible additional switch:
        #  `--exclude <package>` Exclude specified package from the output (multi use)
        #  `--local`        If in a virtualenv that has global access, do not list globally-installed packages.
        #  `--user`         Only output packages installed in user-site.
        #  `--path <path>`  Restrict to the specified installation path for listing packages
        p.add_argument('python',
                       metavar='<python>',
                       help='Python interpreter',
                       nargs=OPTIONAL,
                       default=None)
        return p

    def __init__(self, *,
                 logger: 'Logger',
                 author_schema: Optional['SchemaVersion'] = None,
                 gather_license_texts: bool,
                 add_python_runtime: bool,
                 **__: Any) -> None:
        self._logger = logger
        self._author_schema = author_schema
        self._gather_license_texts = gather_license_texts
        self._add_python_runtime = add_python_runtime

    def __call__(self, *,  # type:ignore[override]
                 import_site: bool,
                 honor_py_env_vars: bool,
                 python: Optional[str],
                 pyproject_file: Optional[str],
                 mc_type: 'ComponentType',
                 **__: Any) -> 'Bom':
        if pyproject_file is None:
            rc = None
        else:
            pyproject = pyproject_load(pyproject_file)
            root_c = pyproject2component(pyproject, ctype=mc_type,
                                         fpath=pyproject_file, author_schema=self._author_schema,
                                         gather_license_texts=self._gather_license_texts,
                                         logger=self._logger)
            root_c.bom_ref.value = 'root-component'
            root_d = tuple(pyproject2dependencies(pyproject))
            rc = (root_c, root_d)

        path: list[str]
        if python:
            path = self.__path4python(python, import_site, honor_py_env_vars)
        elif not import_site or not honor_py_env_vars:
            # the already-running interpreter imported site and honored PYTHON* vars at startup;
            # probe a fresh one with the requested flags
            path = self.__path4python(executable, import_site, honor_py_env_vars)
        else:
            path = sys_path.copy()
        if path[0] in ('', getcwd()):
            path.pop(0)

        bom = make_bom()
        self.__add_components(bom, rc, path=path)
        if self._add_python_runtime:
            py_version = self.__version4python(python, import_site, honor_py_env_vars) \
                if python \
                else python_version()
            self.__add_python_runtime_component(bom, py_version)
        return bom

    def __add_python_runtime_component(self, bom: 'Bom', py_version: str) -> None:
        # the runtime is expected to be provided by the deployment environment, it is not bundled.
        # the implementation (CPython, PyPy, etc.) is intentionally not part of the SBOM.
        runtime_c = Component(
            type=ComponentType.PLATFORM,
            bom_ref='python-runtime',
            name='python',
            version=py_version,
            is_external=True,
        )
        self._logger.info('add component for Python runtime %r', py_version)
        self._logger.debug('add component: %r', runtime_c)
        bom.components.add(runtime_c)
        if bom.metadata.component is None:
            bom.register_dependency(runtime_c)
        else:
            bom.register_dependency(bom.metadata.component, (runtime_c,))

    def __add_components(self, bom: 'Bom',
                         rc: Optional[tuple['Component', Iterable['Requirement']]],
                         **kwargs: Any) -> None:
        all_components: 'T_AllComponents' = {}
        author_fields: dict[Component, tuple[str, tuple[str, ...]]] = {}
        self._logger.debug('distribution context args: %r', kwargs)
        self._logger.info('discovering distributions...')
        for dist in distributions(**kwargs):
            dist_meta = dist.metadata  # see https://packaging.python.org/en/latest/specifications/core-metadata/
            dist_name = dist_meta['Name']
            dist_version = dist_meta['Version']
            component = Component(
                type=ComponentType.LIBRARY,
                bom_ref=f'{dist_name}=={dist_version}',
                name=dist_name,
                version=dist_version,
                description=dist_meta['Summary'] if 'Summary' in dist_meta else None,
                external_references=metadata2extrefs(dist_meta),
                # path of dist-package on disc? naaa... a package may have multiple files/folders on disc
            )

            # region licenses
            component.licenses.update(metadata2licenses(dist_meta, LicenseFactory(),
                                                        gather_texts=self._gather_license_texts))
            if self._gather_license_texts:
                component.licenses.update(pep639_dist2licenses_from_files(dist, logger=self._logger))
            licenses_fixup(component)
            # endregion licenses

            del dist_name, dist_version
            self.__component_add_extref_and_purl(component, packagesource4dist(dist))
            all_components[normalize_packagename(component.name)] = (
                component,
                tuple(map(Requirement, dist.requires or ()))
            )

            self._logger.info('add component for package %r', component.name)
            self._logger.debug('add component: %r', component)
            if self._author_schema:
                # Authors participate in Component equality. Deduplicate first and
                # omit conflicting attribution for otherwise identical distributions.
                names = set(dist_meta.get_all('Author', ()))
                fields = (names.pop() if len(names) == 1 else '', tuple(dist_meta.get_all('Author-email', ())))
                if author_fields.setdefault(component, fields) != fields:
                    author_fields[component] = ('', ())
            else:
                bom.components.add(component)
            del dist_meta

        if rc is not None:
            root_c = rc[0]
            root_c_npname = normalize_packagename(root_c.name)
            root_c_existed = all_components.get(root_c_npname)
            if root_c_existed is not None:
                if self._author_schema:
                    del author_fields[root_c_existed[0]]
                else:
                    bom.components.remove(root_c_existed[0])
            del root_c_existed
            all_components[root_c_npname] = rc
            bom.metadata.component = root_c
            self._logger.debug('root-component: %r', root_c)

        if self._author_schema:
            while author_fields:
                component, fields = author_fields.popitem()
                add_metadata_authors(component, self._author_schema, *fields)
                bom.components.add(component)

        self.__finalize_dependencies(bom, all_components)

    def __finalize_dependencies(self, bom: 'Bom', all_components: 'T_AllComponents') -> None:
        for component, requires in all_components.values():
            component_deps: list[Component] = []
            for req in requires:
                req_component: Optional[Component] = all_components.get(normalize_packagename(req.name), (None,))[0]
                if req_component is None:
                    continue
                if req_component is component:
                    # circulars are a typical thing when extras require other extras
                    continue
                component_deps.append(req_component)
                req_component.properties.update(
                    Property(
                        name=PropertyName.PythonPackageExtra.value,
                        value=normalize_packagename(extra)
                    ) for extra in req.extras
                )
            bom.register_dependency(component, component_deps)

    def __component_add_extref_and_purl(self, component: 'Component',
                                        packagesource: Optional['PackageSource']) -> None:
        purl_qs = {}  # https://github.com/package-url/purl-spec/blob/master/PURL-SPECIFICATION.rst
        purl_subpath = None
        if packagesource is not None:
            if packagesource.subdirectory:
                component.properties.add(Property(
                    name=PropertyName.PythonPackageSourceSubdirectory.value,
                    value=packagesource.subdirectory))
                purl_subpath = packagesource.subdirectory
            if isinstance(packagesource, PackageSourceVcs):
                purl_qs['vcs_url'] = f'{packagesource.vcs}+{packagesource.url}@{packagesource.commit_id}'
                component.properties.add(Property(
                    name=PropertyName.PythonPackageSourceVcsCommitId.value,
                    value=packagesource.commit_id))
                if packagesource.requested_revision:
                    component.properties.add(Property(
                        name=PropertyName.PythonPackageSourceVcsRequestedRevision.value,
                        value=packagesource.requested_revision))
            elif isinstance(packagesource, PackageSourceArchive):
                if '://files.pythonhosted.org/' not in packagesource.url:
                    # skip PURL bloat, do not add implicit information
                    purl_qs['download_url'] = packagesource.url
            packagesource_extref = packagesource2extref(packagesource)
            if packagesource_extref is not None:
                component.external_references.add(packagesource_extref)
            del packagesource_extref
        if packagesource is None or not packagesource.url.startswith('file://'):
            # no purl for locals and unpublished packages
            component.purl = PackageURL(
                type=PurlTypePypi,
                name=component.name,
                version=component.version,
                qualifiers=purl_qs,
                subpath=purl_subpath)

    @staticmethod
    def __py_interpreter(value: str) -> str:
        if not exists(value):
            raise ValueError(f'No such file or directory: {value}')
        if isdir(value):
            for venv_loc in (
                    ('bin', 'python'),  # unix
                    ('Scripts', 'python.exe'),  # win
            ):
                maybe = join(value, *venv_loc)
                if exists(maybe):
                    return maybe
            raise ValueError(f'Failed to find python in directory: {value}')
        return value

    def __version4python(self, python: str, import_site: bool, honor_py_env_vars: bool) -> str:
        cmd = [self.__py_interpreter(python),
               '-c', 'import platform,sys;sys.stdout.write(platform.python_version())']
        if not import_site:
            cmd.insert(1, '-S')
        if not honor_py_env_vars:
            cmd.insert(1, '-E')

        self._logger.debug('fetch `version` from python interpreter cmd: %r', cmd)
        res = run(cmd, capture_output=True, encoding='utf8', shell=False)  # nosec
        version = res.stdout.strip()
        if res.returncode != 0 or len(version) == 0:
            raise RuntimeError('Fail fetching `version` from Python interpreter.\n'
                               f'returncode: {res.returncode}\n'
                               f'stdout: {res.stdout}\n'
                               f'stderr: {res.stderr}\n')
        self._logger.debug('got `version` from Python interpreter: %r', version)
        return version

    def __path4python(self, python: str, import_site: bool, honor_py_env_vars: bool) -> list[str]:
        cmd = [self.__py_interpreter(python),
               '-c', 'import json,sys;json.dump(sys.path,sys.stdout)']
        if not import_site:
            cmd.insert(1, '-S')
        if not honor_py_env_vars:
            cmd.insert(1, '-E')

        self._logger.debug('fetch `path` from python interpreter cmd: %r', cmd)
        res = run(cmd, capture_output=True, encoding='utf8', shell=False)  # nosec
        if res.returncode != 0:
            raise RuntimeError('Fail fetching `path` from Python interpreter.\n'
                               f'returncode: {res.returncode}\n'
                               f'stdout: {res.stdout}\n'
                               f'stderr: {res.stderr}\n')
        self._logger.debug('got `path` from Python interpreter: %r', res.stdout)
        try:
            path = json_loads(res.stdout)
        except JSONDecodeError as err:
            raise ValueError('Fail fetching `path` from Python interpreter.\n'
                             f'stdout: {res.stdout}\n') from err
        if type(path) is not list or any(type(p) is not str for p in path):
            raise TypeError('Fail fetching `path` from Python interpreter.\n'
                            f'stdout: {res.stdout}\n')
        return path
