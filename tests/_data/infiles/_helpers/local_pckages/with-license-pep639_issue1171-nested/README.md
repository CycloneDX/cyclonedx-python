# PEP 639 - issue 1171 - nested license file

see <https://github.com/CycloneDX/cyclonedx-python/issues/1171>

Declares two license files with different texts: `LICENSE` and `licenses/LICENSE`.
Per PEP 639, the built wheel stores them as
`.dist-info/licenses/LICENSE` and `.dist-info/licenses/licenses/LICENSE`.
