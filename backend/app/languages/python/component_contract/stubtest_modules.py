"""Trusted part of the conformance check: the modules to hand mypy's stubtest.

stubtest compiles a package's submodules itself, so a submodule named beside its
package would be compiled twice and mypy would refuse the build ("Duplicate module
named"). stubtest still builds and checks the submodule's stub through the package,
so the submodule is only left out of stubtest's arguments; the literal alias check
still runs over every module. A module stub (a `.pyi` file, not a package's
`__init__.pyi`) compiles no submodules, so a module beside one stays in.

Usage: stubtest_modules.py MODULE... — prints the modules to check, one per line.
The stubs are read from MYPYPATH, as the check's other tools read them (/components
in the image)."""
import os
import sys
from pathlib import Path

# The image sets MYPYPATH=/components; a check outside it names the stubs the same way.
STUBS = Path(os.environ.get('MYPYPATH') or '/components')


def stubtest_modules(modules: list[str]) -> list[str]:
    """`modules` without the repetitions, and without the submodules of a package stub
    named in it: stubtest compiles those through the package, and refuses the build when
    one of them is compiled twice."""
    unique = list(dict.fromkeys(modules))
    packages = {module for module in unique
                if (STUBS.joinpath(*module.split('.')) / '__init__.pyi').is_file()}
    return [module for module in unique
            if not any(module.startswith(f'{package}.') for package in packages)]


def main() -> int:
    checked = stubtest_modules(sys.argv[1:])
    if checked:
        print('\n'.join(checked))
    return 0


if __name__ == '__main__':
    sys.exit(main())