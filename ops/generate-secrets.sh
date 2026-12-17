#!/bin/sh
# Fill a .env file from .env.example, replacing each `change-me` with 256 random bits.
#
# Values already in .env are never changed: the databases store their passwords in
# their volumes on first start, so a new password would lock us out of existing data.
# Uses only POSIX tools, so a machine with nothing but Docker and make can run it.
# Prints variable names, never values.
set -eu
umask 077

example=$1
target=$2

tmp=$(mktemp "$target.XXXXXX")
trap 'rm -f "$tmp"' EXIT

if [ -f "$target" ]; then
    # A placeholder copied over by hand counts as missing.
    grep -v '=change-me$' "$target" > "$tmp" || true
fi

while IFS= read -r line || [ -n "$line" ]; do
    case $line in '' | '#'*) continue ;; esac
    name=${line%%=*}
    value=${line#*=}
    if grep -q "^$name=" "$tmp"; then
        continue
    fi
    if [ "$value" = change-me ]; then
        value=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
        echo "generated $name"
    fi
    printf '%s=%s\n' "$name" "$value" >> "$tmp"
done < "$example"

mv "$tmp" "$target"
echo "$target is ready"
