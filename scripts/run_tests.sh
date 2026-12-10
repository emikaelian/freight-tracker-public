#!/bin/bash
# Runs every test suite, each in its own fresh database, against a throwaway Postgres in Docker:
#   docker run -d --name ft-testdb -e POSTGRES_USER=freight -e POSTGRES_PASSWORD=freight -p 5433:5432 postgres:16-alpine
# One suite: scripts/run_tests.sh test_v548
cd "$(dirname "$0")/.." || exit 1
PY=${PYTHON:-python}
failed=0
suites=("$@")
[ ${#suites[@]} -eq 0 ] && suites=($(ls tests/test_*.py | xargs -n1 basename | sed 's/\.py$//'))
for s in "${suites[@]}"; do
  db="t_${s#test_}"
  docker exec ft-testdb dropdb -U freight --if-exists "$db" >/dev/null 2>&1
  docker exec ft-testdb createdb -U freight "$db" || exit 1
  if DATABASE_URL="postgresql://freight:freight@127.0.0.1:5433/$db" "$PY" -m "tests.$s" >"/tmp/ft-$s.log" 2>&1; then
    echo "ok   $s"
  else
    echo "FAIL $s  (see /tmp/ft-$s.log)"
    failed=$((failed + 1))
  fi
done
echo
echo "${#suites[@]} suites, $failed failed."
[ "$failed" -eq 0 ]
