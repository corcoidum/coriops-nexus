"""4C 수기 장부와 합성 가져오기 전용. 매번 빈 내부망 PG16에서 시작한다."""

import argparse

from close_rehearsal import isolated_stack


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    baseline = parser.parse_args().baseline
    with isolated_stack(server=True) as compose:
        compose("run", "--rm", "--no-deps", "-T", "prepare", "python", "-m", "scripts.ledger_wait_probe",
                "baseline" if baseline else "limited")
