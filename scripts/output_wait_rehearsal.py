"""4C 출력 대기. 기준본에서만 --baseline, 변경본은 기본값으로 실행한다."""

import argparse

from close_rehearsal import isolated_stack


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    baseline = parser.parse_args().baseline
    with isolated_stack(server=True) as compose:
        compose("run", "--rm", "--no-deps", "-T", "prepare", "python", "-m", "scripts.output_wait_probe",
                "baseline" if baseline else "limited")
