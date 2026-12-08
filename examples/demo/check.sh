#!/bin/sh
set -eu

sum() {
  printf '%s\n' "$(($1 + $2))"
}

case "$1" in
  gate)
    test "$(sum 2 3)" = 5
    ;;
  batch)
    test "$(sum 2 3)" = 5
    test "$(sum -2 2)" = 0
    test "$(sum 7 0)" = 7
    ;;
  *)
    exit 2
    ;;
esac
printf '%s passed\n' "$1"
