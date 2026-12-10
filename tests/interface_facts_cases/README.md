# interface_facts cases

Ten tiny fixture repositories, one per build setup (Python with uv, Poetry and requirements files; TypeScript
with npm workspaces, pnpm and Yarn; Java with Maven; Kotlin with Gradle; .NET with central package management
and with packages.config), and the facts each must give.

```
<setup>/repo/        the repository, copied to a temp dir and tracked in a fresh git repository by the test
<setup>/facts.json   the exact output of scripts/interface_facts.py collect() for that checkout
```

`tests/test_interface_facts_cases.py` runs them with the rest of the suite
(`python -m unittest discover -s tests`). It compares each `facts.json` whole, checks that untracked and
ignored files never count, that the same tree gives the same bytes anywhere, and the size caps on generated
repositories.

The repositories are data, kept byte for byte: a BOM, CRLF line endings, a symlink, a file that is not
UTF-8, a file that is not Python 3 and a `package.json` that does not parse are all on purpose. The
repository's `.gitattributes` keeps git from converting line endings here, and the pre-commit formatter
skips this folder. The fixtures' own `test_*.py` and `*.test.ts` files are never run: this folder has no
`__init__.py`, so unittest discovery does not enter it.

licensing-aws holds a copy of each `facts.json` as the inputs of its extract tests. Changing one here means
updating it there too.
