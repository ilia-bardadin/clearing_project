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
MODEL = os.environ.get("MODEL", "deepseek")
MAX_ROUNDS = 3
ROLE_NAMES = {"generator": "генератор", "critic": "критик"}
ACCEPTED = "ВЕРДИКТ: принято"
REJECTED = "ВЕРДИКТ: отклонено"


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


def run_role(role: str, round_number: int, output: Path, lock_fd: int) -> Path:
    pending = pending_path(output)
    pending.unlink(missing_ok=True)
    prompt = (SCENARIO / "roles" / f"{role}.md").read_text(encoding="utf-8").format(
        round=round_number, prev=round_number - 1, output=pending.as_posix(),
    )
    log(f"раунд {round_number}: {role} начал")
    role_log = SCENARIO / f"run_{role}_{round_number}.log"
    # Append so a communication failure followed by a retry retains both attempts.
    with role_log.open("a", encoding="utf-8") as transcript:
        result = subprocess.run(
            ["ai4science", "run", "-m", MODEL, prompt],
            stdin=subprocess.DEVNULL, stdout=transcript, stderr=subprocess.STDOUT,
            pass_fds=(lock_fd,), check=False,
        )
    log(f"раунд {round_number}: {role} закончил, код {result.returncode}")
    if result.returncode != 0:
        raise ValueError(f"{role} завершился с кодом {result.returncode}. Вывод: {role_log}.")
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
        log(f"начало сценария: модель {MODEL}, раундов не больше {MAX_ROUNDS}")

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
