#!/usr/bin/env bash
# Install the tracked maintainer skill into an explicitly selected named profile.
# This script deliberately performs local file copies only.
set -euo pipefail

usage() {
  printf 'Usage: %s /path/to/powersync-maintainer\n' "${0##*/}" >&2
}

if [[ $# -ne 1 ]]; then
  usage
  exit 64
fi

profile_home=$1
if [[ ${profile_home##*/} != "powersync-maintainer" ]]; then
  printf 'Refusing destination: it must be the named powersync-maintainer profile home.\n' >&2
  exit 64
fi

if [[ ! -d $profile_home ]]; then
  printf 'Refusing destination: profile home does not exist: %s\n' "$profile_home" >&2
  exit 66
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
source_skill="$script_dir/../../docs/private-fork/hermes-skill/powersync-private-updates/SKILL.md"
source_reference="${source_skill%/*}/references/cycle-evidence.md"
if [[ ! -f $source_skill ]]; then
  printf 'Source skill is missing: %s\n' "$source_skill" >&2
  exit 66
fi
if [[ ! -f $source_reference ]]; then
  printf 'Source skill reference is missing: %s\n' "$source_reference" >&2
  exit 66
fi

for helper in maintainer_progress.py maintainer_catchup_monitor.py maintainer_completion.py maintainer_supervisor.py; do
  [[ -f "$script_dir/$helper" ]] || { printf 'Missing maintainer helper: %s\n' "$helper" >&2; exit 66; }
done

destination_dir="$profile_home/skills/powersync-private-updates"
mkdir -p -- "$destination_dir/references"
cp -- "$source_reference" "$destination_dir/references/cycle-evidence.md"
cp -- "$source_skill" "$destination_dir/SKILL.md"
mkdir -p -- "$profile_home/scripts"
install -m 700 -- "$script_dir/maintainer_progress.py" "$script_dir/maintainer_catchup_monitor.py" "$script_dir/maintainer_completion.py" "$script_dir/maintainer_supervisor.py" "$profile_home/scripts/"
printf 'Installed powersync-private-updates into %s\n' "$destination_dir" >&2
