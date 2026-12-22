# Python SDK release checklist

The client distribution is `safeledger-client` and the import is `safeledger`.
The server wheel has a separate distribution name. Build from a clean checkout
of the intended release with Python 3.11 or later.

```bash
python -m venv .venv-release
source .venv-release/bin/activate
python -m pip install build twine
python -m build --outdir dist/client sdk/python
python -m twine check --strict dist/client/*
```

Use a fresh output directory for each release. Confirm that the version,
project links and license in the SDK metadata match the release. Inspect
both archives and install each in a separate virtual environment. Run
`python -m pip check` and import `Client` and `LedgerError` from outside
the checkout. Compare the hashes with the GitHub assets.

## Publication gate

Confirm the PyPI project name and maintainer ownership before publishing.
Configure a trusted publisher or use a scoped credential in the release
environment. Never commit credentials. Upload only the verified SDK wheel
and SDK source archive. Keep the server wheel and validation report out of
the upload directory. After publication, install the pinned version in a
fresh environment and verify the published hashes against the release.
