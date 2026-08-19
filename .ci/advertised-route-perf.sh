#!/bin/bash

set -o errexit -o nounset -o pipefail

comparison="${PERF_COMPARISON:?PERF_COMPARISON is required}"
ovn_repo="${PERF_OVN_REPO:?PERF_OVN_REPO is required}"
baseline_ref="${PERF_BASELINE_REF:?PERF_BASELINE_REF is required}"
candidate_ref="${PERF_CANDIDATE_REF:?PERF_CANDIDATE_REF is required}"
scenarios="${PERF_SCENARIOS:?PERF_SCENARIOS is required}"
once_scenarios="${PERF_ONCE_SCENARIOS:-}"
repetitions="${PERF_REPETITIONS:-2}"
order="${PERF_ORDER:-baseline-first}"

if ! [[ "${repetitions}" =~ ^[1-9][0-9]*$ ]]; then
    echo "PERF_REPETITIONS must be a positive integer" >&2
    exit 2
fi

case "${order}" in
    baseline-first)
        sides=(baseline candidate)
        ;;
    candidate-first)
        sides=(candidate baseline)
        ;;
    *)
        echo "PERF_ORDER must be baseline-first or candidate-first" >&2
        exit 2
        ;;
esac

mkdir -p test_results
manifest=test_results/perf-runs.tsv
printf 'comparison\tside\tref\tsha\tscenario\trepetition\tresult_dir\n' \
    > "${manifest}"

{
    date -u '+UTC: %Y-%m-%dT%H:%M:%SZ'
    uname -a
    lscpu
    free -h
    df -h
} > test_results/guest-environment.txt

run_scenario() {
    local side=$1
    local ref=$2
    local sha=$3
    local scenario=$4
    local repetition=$5
    local key prefix result_dir

    if [ ! -f "${scenario}" ]; then
        echo "Scenario not found: ${scenario}" >&2
        exit 2
    fi

    key=$(basename "${scenario}" .yml)
    key=${key#ovn-advertised-route-}
    printf -v prefix '%s--%s--%s--r%02d' \
        "${comparison}" "${side}" "${key}" "${repetition}"
    ./do.sh run "${scenario}" "${prefix}"
    result_dir=$(find test_results -mindepth 1 -maxdepth 1 -type d \
        -name "${prefix}-*" -printf '%f\n' | sort | tail -1)
    if [ -z "${result_dir}" ]; then
        echo "No result directory found for ${prefix}" >&2
        exit 1
    fi

    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
        "${comparison}" "${side}" "${ref}" "${sha}" "${key}" \
        "${repetition}" "${result_dir}" >> "${manifest}"
}

run_side() {
    local side=$1
    local ref
    local sha
    local scenario
    local repetition
    local scenario_list

    if [ "${side}" = baseline ]; then
        ref=${baseline_ref}
    else
        ref=${candidate_ref}
    fi

    rm -rf runtime/ovn
    OVN_REPO="${ovn_repo}" OVN_BRANCH="${ref}" ./do.sh install
    sha=$(git -C runtime/ovn rev-parse HEAD)
    printf '%s\n' "${sha}" > "test_results/${side}-sha"
    if [ "${side}" = candidate ] &&
        cmp -s test_results/baseline-sha test_results/candidate-sha; then
        echo "Baseline and candidate resolved to the same OVN commit" >&2
        exit 2
    fi

    IFS=, read -r -a scenario_list <<< "${scenarios}"
    for ((repetition = 1; repetition <= repetitions; repetition++)); do
        for scenario in "${scenario_list[@]}"; do
            scenario=${scenario//[[:space:]]/}
            run_scenario \
                "${side}" "${ref}" "${sha}" "${scenario}" "${repetition}"
        done
    done

    if [ -n "${once_scenarios}" ]; then
        IFS=, read -r -a scenario_list <<< "${once_scenarios}"
        for scenario in "${scenario_list[@]}"; do
            scenario=${scenario//[[:space:]]/}
            run_scenario "${side}" "${ref}" "${sha}" "${scenario}" 0
        done
    fi
}

for side in "${sides[@]}"; do
    run_side "${side}"
done

./utils/logs-checker.sh
