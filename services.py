import logging
import subprocess
from datetime import datetime
from pathlib import Path

from docx import Document
from docx.shared import Pt
from docxtpl import DocxTemplate

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "docs_templates"
OUTPUT_DIR = Path("/tmp/buxgalteriya_web")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def _safe(name: str) -> str:
    return "".join(c for c in str(name) if c.isalnum() or c in "-_") or "x"


def _fmt_int(num) -> str:
    try:
        f = float(num)
        if f.is_integer():
            return f"{int(f):,}".replace(",", " ")
        return str(f)
    except Exception:
        return str(num)


def render_shartnoma(company: str, data: dict) -> Path:
    doc = DocxTemplate(str(TEMPLATES_DIR / company / "shartnoma.docx"))
    doc.render(data)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = OUTPUT_DIR / f"shartnoma_{company}_{_safe(data.get('shartnoma_raqami'))}_{ts}.docx"
    doc.save(str(path))
    return path


def render_spetsifikatsiya(company: str, data: dict) -> Path:
    doc = DocxTemplate(str(TEMPLATES_DIR / company / "spetsifikatsiya.docx"))
    items = data.get("items", [])
    jami = data.get("jami_summa", 0)
    doc.render(
        {
            "spek_raqami": data.get("spek_raqami", ""),
            "jami_summa": _fmt_int(jami),
        }
    )
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = OUTPUT_DIR / f"spetsifikatsiya_{company}_{_safe(data.get('spek_raqami'))}_{ts}.docx"
    doc.save(str(path))
    _insert_table_in_place(str(path), items, jami)
    return path


def _insert_table_in_place(docx_path: str, items: list, jami) -> None:
    doc = Document(docx_path)
    target = None
    for para in doc.paragraphs:
        if "@@TABLE@@" in para.text:
            target = para
            break
    if target is None:
        target = doc.add_paragraph()

    table = doc.add_table(rows=1 + len(items) + 1, cols=5)
    table.style = "Table Grid"
    headers = [
        "Наименование товаров",
        "Ед. изм.",
        "Количество",
        "Цена с НДС",
        "Стоимость поставки с учетом НДС",
    ]
    for i, h in enumerate(headers):
        cell = table.rows[0].cells[i]
        cell.text = h
        for para in cell.paragraphs:
            for run in para.runs:
                run.bold = True
                run.font.size = Pt(10)

    for idx, item in enumerate(items, start=1):
        row = table.rows[idx]
        values = [
            item.get("dori_nomi", ""),
            item.get("unit", "упак"),
            _fmt_int(item.get("miqdori", 0)),
            _fmt_int(item.get("narxi", 0)),
            _fmt_int(item.get("umumiy_narxi", 0)),
        ]
        for cell, value in zip(row.cells, values):
            cell.text = str(value)
            for para in cell.paragraphs:
                for run in para.runs:
                    run.font.size = Pt(10)

    total_row = table.rows[-1]
    total_row.cells[0].text = "ИТОГО"
    total_row.cells[4].text = _fmt_int(jami)
    for cell in total_row.cells:
        for para in cell.paragraphs:
            for run in para.runs:
                run.bold = True
                run.font.size = Pt(10)

    target._p.addprevious(table._tbl)
    target._p.getparent().remove(target._p)
    doc.save(docx_path)


def convert_to_pdf(docx_path: Path) -> Path | None:
    try:
        result = subprocess.run(
            [
                "libreoffice",
                "--headless",
                "--convert-to",
                'pdf:writer_pdf_Export:{"ExportFormFields":false}',
                "--outdir",
                str(docx_path.parent),
                str(docx_path),
            ],
            check=True,
            timeout=120,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        logger.info("LibreOffice: %s", result.stdout.decode(errors="replace"))
    except Exception as exc:
        logger.error("PDF conversion failed: %s", exc)
        return None

    pdf = docx_path.with_suffix(".pdf")
    return pdf if pdf.exists() else None
