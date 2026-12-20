# aon_signin (vendored)

Python module of the AoN Sign-In Spec, copied unchanged from the private repo `aon082910/aon-signin`,
tag `v2.0.0` (commit `ca2099e`), folder `python/aon_signin/`. `testdata/cases.json` is that tag's
`conformance/cases.json`.

Do not edit these files here. To update: copy the module **and** `cases.json` together from a newer
tag (the tests fail on an older `cases.json`), then run `pytest app/aon_signin` and the app tests.

Needs `argon2-cffi` and `bcrypt` (in `requirements.txt`). The 2.0 parts (`oidc.py`, `totp.py`, `step.py`)
use only the standard library.
