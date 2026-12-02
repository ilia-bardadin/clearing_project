"""Run the two roles sequentially and resume from published bus entries."""

import fcntl
import hashlib
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BUS = Path("bus")
SCENARIO = Path("scenario")
INDEX = BUS / "INDEX.md"
GENERATOR_MODEL = os.environ.get("MODEL", "qwen35")
CRITIC_MODEL = "deepseek"
CRITIC_MAX_TOKENS = 32_000
MAX_ROUNDS = 3
ROLE_NAMES = {"generator": "генератор", "critic": "критик"}
ACCEPTED = "ВЕРДИКТ: принято"
REJECTED = "ВЕРДИКТ: отклонено"
REVIEW_START = "<<<HW3_REVIEW>>>"
REVIEW_END = "<<<END_HW3_REVIEW>>>"


def timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(message: str) -> None:
    entry = f"{timestamp()} {message}"
    with (SCENARIO / "journal.log").open("a", encoding="utf-8") as journal:
        print(entry, file=journal)
    print(entry, flush=True)


def register(role: str, path: Path) -> None:
    prefix = f" | {ROLE_NAMES[role]} | {path} | sha256 "
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if INDEX.exists():
        for entry in INDEX.read_text(encoding="utf-8").splitlines():
            if prefix in entry:
                if entry.partition(prefix)[2] != digest:
                    raise ValueError(f"Содержимое {path} изменилось после публикации на шине.")
                return
    with INDEX.open("a", encoding="utf-8") as index:
        print(f"{timestamp()}{prefix}{digest}", file=index)


def pending_path(output: Path) -> Path:
    return output.with_name(f".{output.stem}.pending.md")


def review_input(round_number: int) -> tuple[str, str]:
    draft = BUS / f"draft_{round_number}.md"
    args = [str(SCENARIO / "check_card.py"), str(draft), "--round", str(round_number), "--source"]
    result = subprocess.run([sys.executable, *args], capture_output=True, text=True, check=False)
    source = result.stdout.strip() or result.stderr.strip() or "Команда не вернула результат."
    verification = f"`python3 {' '.join(args)}` → код {result.returncode}, {source.splitlines()[0]}"
    numbered = "\n".join(f"{number} | {line}" for number, line in enumerate(
        draft.read_text(encoding="utf-8").splitlines(), start=1,
    ))
    prompt = f"\n\n<карточка>\n{numbered}\n</карточка>\n\n<вывод_проверки>\n{source}\n</вывод_проверки>"
    return verification, prompt


def save_review(response: str, pending: Path, verification: str) -> None:
    lines = [line.strip() for line in response.splitlines()]
    if lines.count(REVIEW_START) != 1 or lines.count(REVIEW_END) != 1:
        raise ValueError("Критик завершился без полного блока рецензии в терминале.")
    start, end = lines.index(REVIEW_START), lines.index(REVIEW_END)
    review = lines[start + 1:end]
    if len(review) < 2 or review[0] not in (ACCEPTED, REJECTED) or not any(review[1:]):
        raise ValueError("Критик вернул неполный вердикт или пустое обоснование.")
    pending.write_text("\n".join([review[0], "", f"Командная проверка: {verification}", "", *review[1:]]) + "\n",
                       encoding="utf-8")


def run_role(role: str, round_number: int, output: Path, lock_fd: int) -> Path:
    pending = pending_path(output)
    pending.unlink(missing_ok=True)
    prompt = (SCENARIO / "roles" / f"{role}.md").read_text(encoding="utf-8").format(
        round=round_number, prev=round_number - 1, output=pending.as_posix(),
    )
    model = GENERATOR_MODEL
    env = None
    settings = f"модель {model}"
    verification = None
    if role == "critic":
        model = CRITIC_MODEL
        env = dict(os.environ, GOOSE_MAX_TOKENS=str(CRITIC_MAX_TOKENS))
        settings = f"модель {model}, лимит ответа {CRITIC_MAX_TOKENS} токенов"
        verification, material = review_input(round_number)
        prompt += material
    log(f"раунд {round_number}: {role} начал ({settings})")
    role_log = SCENARIO / f"run_{role}_{round_number}.log"
    # Append so a communication failure followed by a retry retains both attempts.
    with role_log.open("a+b") as transcript:
        start = transcript.tell()
        result = subprocess.run(
            ["ai4science", "--no-lean", "run", "-m", model, prompt],
            stdin=subprocess.DEVNULL, stdout=transcript, stderr=subprocess.STDOUT,
            env=env, pass_fds=(lock_fd,), check=False,
        )
        if result.returncode == 0 and verification is not None:
            transcript.seek(start)
            response = transcript.read().decode("utf-8", errors="replace")
    log(f"раунд {round_number}: {role} закончил, код {result.returncode}")
    if result.returncode != 0:
        raise ValueError(f"{role} завершился с кодом {result.returncode}. Вывод: {role_log}.")
    if verification is not None:
        save_review(response, pending, verification)
    if pending.is_symlink() or not pending.is_file() or not pending.read_text(encoding="utf-8").strip():
        raise ValueError(f"{role} не записал результат в {pending}.")
    return pending


def verdict(review: Path) -> str:
    first_line = review.read_text(encoding="utf-8").partition("\n")[0]
    if first_line not in (ACCEPTED, REJECTED):
        raise ValueError(f"{review}: первая строка должна содержать точный вердикт из задания.")
    return first_line


def run(lock_fd: int) -> int:
    if INDEX.exists() or (BUS / "draft_1.md").exists():
        log("продолжение по опубликованным записям шины")
    else:
        log(f"начало сценария: раундов не больше {MAX_ROUNDS}")

    for round_number in range(1, MAX_ROUNDS + 1):
        draft = BUS / f"draft_{round_number}.md"
        review = BUS / f"review_{round_number}.md"
        if not draft.exists():
            run_role("generator", round_number, draft, lock_fd).replace(draft)
        register("generator", draft)

        if not review.exists():
            original = draft.read_bytes()
            try:
                pending = run_role("critic", round_number, review, lock_fd)
            finally:
                if draft.is_symlink() or not draft.is_file() or draft.read_bytes() != original:
                    restored = pending_path(draft)
                    restored.unlink(missing_ok=True)
                    restored.write_bytes(original)
                    restored.replace(draft)
                    raise ValueError(f"Критик изменил {draft}. Восстановлена карточка генератора.")
            if verdict(pending) == ACCEPTED:
                check = subprocess.run(
                    [sys.executable, str(SCENARIO / "check_card.py"), str(draft), "--round", str(round_number)],
                    capture_output=True, text=True, check=False,
                )
                log(f"раунд {round_number}: проверка карточки, код {check.returncode}: {(check.stdout or check.stderr).strip()}")
                if check.returncode:
                    raise ValueError("Вердикт критика расходится с проверкой карточки.")
            pending.replace(review)

        register("critic", review)
        if verdict(review) == ACCEPTED:
            log(f"итог: карточка принята в раунде {round_number}")
            return 0
        log(f"раунд {round_number}: карточка отклонена")

    log("итог: карточка не принята за три раунда")
    return 1


def main() -> int:
    BUS.mkdir(exist_ok=True)
    with (BUS / ".hw3.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Сценарий уже запущен в этой рабочей копии.", file=sys.stderr)
            return 2
        try:
            return run(lock.fileno())
        except (OSError, ValueError) as error:
            log(f"сценарий остановлен: {error}")
            return 2


if __name__ == "__main__":
    sys.exit(main())
