# package E -- from a local VCS repository

This package is used to showcase/test dependencies that are installed or locked
from a **local VCS repository**, e.g. `git+file:///path/to/e_vcs`.

The VCS repository itself is not part of this project's source control.
It is created on demand, by running

```shell
python init_repo.py
```

The script does the following:
- if a `.git` folder exists already, it does nothing.
- otherwise, it runs `git init` in this folder, sets a fixed author and branch name,
  and commits all files with a fixed date.
  This way, the commit hash is reproducible on every machine.

Testbeds that depend on this package call `init_repo.py` before installing/locking.

URLs to this repository must be absolute (`git+file:///...`);
relative URLs are not supported for VCS installs by pip.
