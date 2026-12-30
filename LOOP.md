# Maintainer runs

tracker: github
landing: pr
gate: just check
ci-required: ci-success
ci-budget: 24m
guarded-paths: src/airsweeper/schema.sql, src/airsweeper/viewer/auth.py, src/airsweeper/viewer/access.py, src/airsweeper/viewer/migrate.py, src/airsweeper/viewer/sql/**, deploy/cluster/init.sql, .github/workflows/publish.yml, .github/workflows/release-please.yml, .github/privacy/**, bin/leak-scan, bin/leak-terms-hash, leak-patterns.public.txt, leak-scan.*, hooks/**, LOOP.md

Run the narrowest relevant check locally. CI runs the full gate on each head.
Changes to guarded paths need a review verdict on the exact head before auto-merge.
