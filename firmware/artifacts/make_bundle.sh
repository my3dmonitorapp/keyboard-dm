#!/usr/bin/env bash
set -euo pipefail

repo_dir=$(cd "$(dirname "$0")/../.." && pwd)
artifact_dir="$repo_dir/firmware/artifacts"
source_commit=$(git -C "$repo_dir" rev-parse HEAD)
build_date=$(date -u -d "@$(git -C "$repo_dir" show -s --format=%ct HEAD)" +%Y-%m-%d)
version=f3.0.0

if [[ "${1:-}" == "--verify" ]]; then
    exec python3 "$repo_dir/scripts/verify_artifacts.py"
fi
if [[ $# -ne 0 ]]; then
    echo "usage: $0 [--verify]" >&2
    exit 2
fi

sha() { sha256sum "$1" | cut -d ' ' -f 1; }
size() { stat -c %s "$1"; }
write_manifest() {
    local family=$1 boot_offset=$2 flash_freq=$3
    local boot="$artifact_dir/$family/bootloader.bin"
    local part="$artifact_dir/$family/partition-table.bin"
    local app="$artifact_dir/$family/kbdm_$family.bin"
    local output="$artifact_dir/manifests/kbdm-$family.json"
    mkdir -p "$artifact_dir/manifests"
    {
        printf '{\n'
        printf '  "schema": "keyboard-dm/firmware-manifest/1",\n'
        printf '  "name": "kbdm-%s",\n' "$family"
        printf '  "version": "%s",\n' "$version"
        printf '  "chip_family": "%s",\n' "$family"
        printf '  "flash_size": "4MB",\n'
        printf '  "flash_mode": "dio",\n'
        printf '  "flash_freq": "%s",\n' "$flash_freq"
        printf '  "images": [\n'
        printf '    {"file_name": "bootloader.bin", "offset": %s, "sha256": "%s", "size_bytes": %s},\n' "$boot_offset" "$(sha "$boot")" "$(size "$boot")"
        printf '    {"file_name": "partition-table.bin", "offset": 32768, "sha256": "%s", "size_bytes": %s},\n' "$(sha "$part")" "$(size "$part")"
        printf '    {"file_name": "kbdm_%s.bin", "offset": 65536, "sha256": "%s", "size_bytes": %s}\n' "$family" "$(sha "$app")" "$(size "$app")"
        printf '  ]\n}\n'
    } > "$output"
}

write_manifest esp32 4096 40m
write_manifest esp32c3 0 80m

{
    printf 'Keyboard DM firmware artifact versions\n'
    printf 'version=%s\n' "$version"
    printf 'source_commit=%s\n' "$source_commit"
    printf 'build_date=%s\n' "$build_date"
    printf 'esp_idf=v5.1.6\n'
} > "$artifact_dir/VERSIONS.txt"

{
    printf 'Keyboard DM verified firmware bundle\n'
    printf 'Build host: RTX (local system hostname: %s)\n' "$(hostname)"
    printf 'ESP-IDF: v5.1.6\n'
    printf 'Source commit: %s\n' "$source_commit"
    printf 'Build date: %s\n' "$build_date"
    printf 'Version: %s\n' "$version"
    printf 'Verification: reproducible build; compile-only; no physical device I/O; not hardware-tested.\n'
    printf 'A later reproducible rebuild can be checked against the committed manifests.\n'
    printf 'Checksums below cover every committed bundle file; BUNDLE.txt is excluded to avoid a self-referential digest.\n\n'
    find "$artifact_dir" -type f ! -name BUNDLE.txt ! -name '*.elf' -printf '%P\n' \
        | LC_ALL=C sort \
        | while IFS= read -r relative; do
            printf '%s  %s\n' "$(sha "$artifact_dir/$relative")" "$relative"
        done
} > "$artifact_dir/BUNDLE.txt"
