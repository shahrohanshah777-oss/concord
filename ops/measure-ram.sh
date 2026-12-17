#!/bin/sh
# Print the average idle memory use of each running container as a Markdown table.
# Usage: measure-ram.sh [settle_seconds] [samples]
set -eu

settle=${1:-60}
samples=${2:-5}

ids=$(docker ps --quiet --filter label=com.docker.compose.project=concord)
if [ -z "$ids" ]; then
    echo "The stack is not running. Run 'make up' first." >&2
    exit 1
fi

echo "Letting the stack settle for ${settle}s, then taking $samples samples..." >&2
sleep "$settle"

i=0
while [ "$i" -lt "$samples" ]; do
    # shellcheck disable=SC2086  # one argument per container id
    docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' $ids
    i=$((i + 1))
done | awk -v samples="$samples" '
    {
        value = $2 + 0
        if ($2 ~ /GiB$/) value *= 1024
        else if ($2 ~ /KiB$/) value /= 1024
        else if ($2 !~ /MiB$/) { print "unexpected unit: " $2 > "/dev/stderr"; failed = 1; exit 1 }
        sum[$1] += value
    }
    END {
        if (failed) exit 1
        print "| Container | Idle RAM (MiB) |"
        print "|---|---:|"
        for (name in sum) {
            printf "| %s | %.0f |\n", name, sum[name] / samples | "sort"
            total += sum[name] / samples
        }
        close("sort")
        printf "| **Total** | **%.0f** |\n", total
    }'
