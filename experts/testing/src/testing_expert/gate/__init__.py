"""Go or no-go check of the connected-test features (PLAN P4.25): `python -m testing_expert.gate`.

It lives outside `graph/` because it needs `features/` and `model/`, and `features/` needs `graph/`.
Only `collect` (and the command itself) reads files, the database or clones; the rest is pure.
"""
