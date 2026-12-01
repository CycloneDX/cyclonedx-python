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

"""
Turn this folder into a local git repository with a reproducible commit -- see README.md.
"""

from os import environ
from os.path import dirname, isdir, join
from subprocess import check_call  # nosec:B404
from sys import stderr

__all__ = ['main', 'repo_dir']

repo_dir = dirname(__file__)

# fixed author/committer and dates, so the commit hash is reproducible
_GIT_ENV = {
    'GIT_AUTHOR_DATE': '2026-01-01T00:00:00Z',
    'GIT_COMMITTER_DATE': '2026-01-01T00:00:00Z',
}
_GIT_CONFIG = (
    ('user.name', 'CycloneDX Python testbed'),
    ('user.email', 'testbed@cyclonedx.example'),
    ('commit.gpgsign', 'false'),
    # normalize line endings on commit, so checkouts with CRLF result in the same commit hash
    ('core.autocrlf', 'input'),
)


def git(*args: str) -> None:
    call = ('git', *args)
    print('+ ', *call, file=stderr)
    check_call(call, cwd=repo_dir, env={**environ, **_GIT_ENV}, shell=False)  # nosec:B603 B607


def main() -> None:
    if isdir(join(repo_dir, '.git')):
        print('git repository exists already - skip', file=stderr)
        return
    git('init', '--quiet', '--initial-branch=main')
    for key, value in _GIT_CONFIG:
        git('config', '--local', key, value)
    git('add', '--all')
    git('commit', '--quiet', '--message=initial')


if __name__ == '__main__':
    main()
