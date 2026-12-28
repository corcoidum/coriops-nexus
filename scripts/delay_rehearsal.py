"""4C 단일 Uvicorn과 새 PG16. 내부망 외부에는 포트를 열지 않는다."""

from close_rehearsal import isolated_stack


if __name__ == "__main__":
    with isolated_stack(server=True) as compose:
        compose("run", "--rm", "--no-deps", "-T", "prepare", "python", "-m", "scripts.delay_probe")
