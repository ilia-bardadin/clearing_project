"""Check the form of the Trout et al. source card and its PDF page citations."""

import argparse
import re
import sys
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError

ROOT = Path(__file__).resolve().parent.parent
DOI = "10.3390/ijtm6010007"
PDF = Path("literature/trout2026.pdf")
FIELDS = (
    "Модель исследования",
    "Условия применения флуоресцеина",
    "Результат ОКТ",
)
PAGE = r"\[PDF с\. ([1-9][0-9]*)\]"


def check_card(card: Path, round_number: int, *, show_source: bool = False) -> str:
    lines = card.read_text(encoding="utf-8").rstrip().splitlines()
    headers = ["роль: генератор", f"раунд: {round_number}", f"DOI: {DOI}"]
    if lines[:3] != headers:
        raise ValueError("Строки 1–3: ожидаются роль генератора, номер раунда и заданный DOI.")
    if lines[3:4] == ["PDF: недоступен"]:
        reason = lines[4] if len(lines) > 4 else "причина не указана"
        raise ValueError(f"PDF недоступен ({reason}).")
    if lines[3:5] != [f"PDF: {PDF.as_posix()}", ""] or len(lines) != 5 + len(FIELDS):
        raise ValueError("После DOI ожидаются путь к PDF, пустая строка и три пункта карточки.")

    cited_pages = {1}
    with (ROOT / PDF).open("rb") as source:
        if source.read(5) != b"%PDF-":
            raise ValueError(f"{PDF}: файл не начинается с сигнатуры PDF.")
        source.seek(0)
        reader = PdfReader(source)
        page_count = len(reader.pages)

        for line_number, (label, line) in enumerate(zip(FIELDS, lines[5:]), start=6):
            match = re.fullmatch(rf"- {re.escape(label)}: (.+?)\s+((?:{PAGE}\s*)+)", line)
            if not match or not match.group(1).strip() or "[PDF с." in match.group(1):
                raise ValueError(f"Строка {line_number}: ожидаются пункт «{label}» и ссылка [PDF с. N].")
            for page in map(int, re.findall(PAGE, match.group(2))):
                if page > page_count:
                    raise ValueError(f"Строка {line_number}: страница {page} за пределами PDF ({page_count} стр.).")
                cited_pages.add(page)

        status = f"ПРОЙДЕНО: DOI {DOI}, все три пункта и ссылки на страницы PDF ({page_count} стр.)."
        if not show_source:
            return status
        sections = [status]
        for page in sorted(cited_pages):
            page_text = reader.pages[page - 1].extract_text().strip()
            sections.append(f"PDF с. {page}\n{page_text or '[Текст страницы извлечь не удалось]'}")
        return "\n\n".join(sections)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("card", type=Path)
    parser.add_argument("--round", type=int, required=True)
    parser.add_argument("--source", action="store_true", help="Показать первую и цитируемые страницы PDF.")
    args = parser.parse_args()
    try:
        print(check_card(args.card, args.round, show_source=args.source))
    except (OSError, ValueError, PyPdfError) as error:
        print(f"ОТКЛОНЕНО: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
