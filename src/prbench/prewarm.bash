# Sourced by noninteractive Bash for this warm adapter invocation only.
# The runner invokes the same launcher once per mode. Never pass the hook
# down to the launcher's children, including Cargo and the live session.
unset BASH_ENV PRBENCH_HOOK
if [[ $PWD == "$PRBENCH_TREE" ]]; then
    case ${WINMAC_PREWARM:-0} in
        only|recent)
            if [[ $WINMAC_PREWARM == only ]]; then
                export WINMAC_PREWARM_JOBS="$PRBENCH_SHADER_JOBS"
            else
                export WINMAC_PREWARM_JOBS=1
            fi
            printf 'pr-bench prewarm %s jobs=%s\n' "$WINMAC_PREWARM" "$WINMAC_PREWARM_JOBS" >&2
            ;;
    esac
fi
unset PRBENCH_TREE PRBENCH_SHADER_JOBS
