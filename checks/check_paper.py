"""Проверка каркаса статьи и обезличенного PDF для подачи."""

import argparse
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARTICLE = ROOT / "article"
DRAFT_FILES = (
    "AGENTS.md", "STATUS.md", "diary.md", "GLOSSARY.md",
    "WRITING.md", "research/problem.md", "lit/lit.md", "article/paper.tex",
    "article/ai4science_ysda.cls",
)


def read_text(relative_path):
    path = ROOT / relative_path
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def check_glossary(check):
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in read_text("GLOSSARY.md").splitlines()
        if line.startswith("|")
    ]
    entries = rows[2:]
    check(
        len(rows) > 2
        and rows[0][-1] == "В коде или данных"
        and all(len(entry) == 4 and all(entry) for entry in entries),
        "у каждого обозначения заполнен столбец «В коде или данных»",
    )
    check(
        bool(entries) and len({entry[0] for entry in entries}) == len(entries),
        "обозначения в глоссарии уникальны",
    )


def check_pdf(check):
    pdf = ARTICLE / "paper.pdf"
    check(pdf.is_file(), "есть обезличенный article/paper.pdf")
    if not pdf.is_file():
        return

    tools_available = all(shutil.which(tool) for tool in ("pdfinfo", "pdftotext"))
    check(tools_available, "доступны pdfinfo и pdftotext")
    if not tools_available:
        return

    info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True)
    first_page = subprocess.run(
        ["pdftotext", "-l", "1", str(pdf), "-"], capture_output=True, text=True
    )
    readable = info.returncode == 0 and first_page.returncode == 0
    check(readable, "PDF читается")
    if not readable:
        return

    author = re.search(r"^Author:[ \t]*(.*)$", info.stdout, flags=re.M)
    check(not author or not author.group(1).strip(), "поле автора в метаданных PDF пустое")
    page_text = " ".join(first_page.stdout.split())
    check(
        "Анонимные авторы" in page_text or "Anonymous authors" in page_text,
        "на первой странице указаны анонимные авторы",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scaffold", action="store_true", help="проверить шаг 1 без PDF")
    args = parser.parse_args()

    results = []

    def check(ok, message):
        results.append(bool(ok))
        print(f"{'да' if ok else 'НЕТ':>3}  {message}")

    for relative_path in DRAFT_FILES:
        check((ROOT / relative_path).is_file(), f"есть {relative_path}")

    for relative_path in ("AGENTS.md", "research/problem.md", "lit/lit.md", "GLOSSARY.md"):
        plain_text = re.sub(r"\x60[^\x60]*\x60", "", read_text(relative_path))
        check(
            not re.search(r"<[А-Яа-яЁё][^>]*>", plain_text),
            f"{relative_path} заполнен",
        )
    dated_entries = re.findall(r"^## \d{4}-\d{2}-\d{2}\b", read_text("diary.md"), flags=re.M)
    check(len(dated_entries) >= 3, "в журнале не меньше трёх записей с датой")
    check(any((ROOT / "results").glob("*_beta.csv")), "в results/ есть рассчитанные спектры β")

    check_glossary(check)

    source = re.sub(r"(?<!\\)%.*", "", read_text("article/paper.tex"))
    document_class = re.search(r"\\documentclass(?:\[([^\]]*)\])?\{ai4science_ysda\}", source)
    check(
        document_class and "final" not in {option.strip() for option in (document_class.group(1) or "").split(",")},
        "рукопись использует класс курса в обезличенном режиме",
    )
    for heading in ("Проверка", "Ограничения"):
        check(bool(re.search(r"\\section\*?\{" + heading + r"\}", source)), f"есть раздел «{heading}»")
    check(bool(re.search(r"\\(porozhdeno|napisano|istochnik)\b", source)), "есть пометки авторства")
    check(r"\begin{aiusage}" in source, "есть раздел об использовании ИИ")

    citations = {
        key.strip()
        for group in re.findall(r"\\cite\{([^}]*)\}", source)
        for key in group.split(",")
    }
    bibliography = set(re.findall(r"\\bibitem\{([^}]*)\}", source))
    literature_rows = re.findall(
        r"^\|\s*\d+\s*\|\s*\x60([^\x60]+)\x60\s*\|(.*)$",
        read_text("lit/lit.md"),
        flags=re.M,
    )
    registered = {key for key, _ in literature_rows}
    check(bool(citations) and citations <= bibliography, "ссылки определены в библиографии LaTeX")
    check(bool(bibliography) and bibliography <= registered, "записи библиографии есть в lit/lit.md")
    check(
        bool(literature_rows) and all(re.search(r"10\.\d{4,}/|W\d{6,}", row) for _, row in literature_rows),
        "литературные записи содержат DOI или OpenAlex ID",
    )

    if not args.scaffold:
        check_pdf(check)

    print(f"\nПройдено {sum(results)} из {len(results)}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
