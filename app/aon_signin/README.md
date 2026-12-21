# aon_signin (vendored)

Python module of the AoN Sign-In Spec, copied unchanged from the private repo `aon082910/aon-signin`,
tag `v2.1.0` (merge commit `b0385481e4454a5005a179172183edadd4a066cb`), folder `python/aon_signin/`.
`testdata/cases.json` is that tag's `conformance/cases.json`.

Do not edit these files here. To update: copy the module **and** `cases.json` together from a newer
tag (the tests fail on an older `cases.json`), then run `pytest app/aon_signin` and the app tests.

Needs `argon2-cffi` and `bcrypt` (in `requirements.txt`). The 2.0 parts (`oidc.py`, `totp.py`, `step.py`)
use only the standard library. The optional 2.1 parts are not imported by the package: `seal.py` (the authenticator
secret at rest, needs `cryptography`, used by `app/signin.py`), `sso.py` and `one_account.py` (not used here: Model Hub
keeps its own provider requests and its own accounts). Their tests run too (`cryptography` and `segno` are in
`requirements.txt`).
