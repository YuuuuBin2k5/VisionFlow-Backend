#!/bin/sh
set -eu

case "${BENCHMARK_RUN_ID:-}" in
    ''|*[!A-Za-z0-9._-]*)
        echo "BENCHMARK_RUN_ID is missing or invalid." >&2
        exit 2
        ;;
esac

for secret_path in /run/secrets/pexels_api_key /run/secrets/pixabay_api_key; do
    if [ ! -s "$secret_path" ]; then
        echo "Required benchmark secret is missing: $(basename "$secret_path")" >&2
        exit 2
    fi
done

# Secrets enter the benchmark process only after container creation. They are
# not Docker image layers, Compose environment values or report artifacts.
PEXELS_API_KEY="$(cat /run/secrets/pexels_api_key)"
PIXABAY_API_KEY="$(cat /run/secrets/pixabay_api_key)"
export PEXELS_API_KEY PIXABAY_API_KEY

output_dir="/reports/$BENCHMARK_RUN_ID"
checkpoint="$output_dir/.benchmark.checkpoint.json"
umask 077
if [ -e "$output_dir" ]; then
    if [ ! -f "$checkpoint" ]; then
        echo "Refusing to resume without a compatible checkpoint: $output_dir" >&2
        exit 2
    fi
    for final_artifact in asset_benchmark.json asset_benchmark.csv asset_benchmark.metadata.json; do
        if [ -e "$output_dir/$final_artifact" ]; then
            echo "Refusing to overwrite a completed benchmark artifact: $output_dir/$final_artifact" >&2
            exit 2
        fi
    done
else
    mkdir -p "$output_dir"
fi

python --version > "$output_dir/python-version.txt"
python -m pip freeze > "$output_dir/python-packages.txt"
python scripts/preflight_asset_phase8.py --output "$output_dir/preflight.json"
python scripts/benchmark_asset_resolver_v2.py \
    --output-dir "$output_dir" \
    --checkpoint "$checkpoint"
python scripts/validate_asset_benchmark_packet.py \
    "$output_dir/asset_benchmark.metadata.json" \
    "$output_dir/asset_benchmark.json" \
    "$output_dir/asset_benchmark.csv"
rm -f "$checkpoint"

echo "Benchmark packet ready: $output_dir"
