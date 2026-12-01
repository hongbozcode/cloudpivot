from contextlib import closing
from datetime import date, time, timedelta
from functools import partial
from logging import getLogger
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from xml.sax.saxutils import escape
from zipfile import ZipFile

from docx import Document
from langchain_core.tools import ToolException, tool
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula
from pptx import Presentation
from pptx.shapes.group import GroupShape
from pydantic import BaseModel, Field
from pypdfium2 import PdfDocument
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import Paragraph, SimpleDocTemplate

from content.file_preview import MAX_PREVIEW_BYTES, pdf_lock
from content.run_artifacts import is_artifact_path
from content.workspace import get_workspace_root
from utils.doc_utils.os_utils import resolve_workspace_path, workspace_path


logger = getLogger(__name__)
DOCUMENT_FORMATS = {'.pdf', '.pptx', '.docx', '.xlsx'}
MAX_READ_ITEMS = 25
MAX_READ_COLUMNS = 30
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
Text = Annotated[str, Field(max_length=12_000)]
Cell = Annotated[str, Field(max_length=32_767)] | int | float | bool | None
Row = Annotated[list[Cell], Field(min_length=1, max_length=100)]
Rows = Annotated[list[Row], Field(min_length=1, max_length=1000)]


class Slide(BaseModel):
    title: Annotated[str, Field(min_length=1, max_length=150)]
    bullets: list[Annotated[str, Field(max_length=250)]] = Field(default_factory=list, max_length=8)


class Worksheet(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=31)]
    rows: Rows


def _document_path(root: Path, file_path: str) -> Path:
    path = resolve_workspace_path(file_path, root)
    if path.suffix.lower() not in DOCUMENT_FORMATS or path.relative_to(root).parts[0].casefold() in {
        'builtin-skills', 'personal-skills',
    }:
        raise ToolException('请选择当前会话工作区中的 PDF、PPTX、DOCX 或 XLSX 路径。')
    return path


def _range(count: int, start: int, end: int | None) -> tuple[range, int | None]:
    if start < 1 or (end is not None and end < start) or start > max(count, 1):
        raise ToolException('请指定有效的范围，序号从 1 开始。')
    requested_end = count if end is None else min(end, count)
    last = min(requested_end, start + MAX_READ_ITEMS - 1)
    return range(start, last + 1), last + 1 if last < requested_end else None


def _slide_blocks(shapes):
    for shape in shapes:
        if isinstance(shape, GroupShape):
            yield from _slide_blocks(shape.shapes)
        elif shape.has_text_frame:
            if shape.text:
                yield {'text': shape.text}
        elif shape.has_table:
            yield {'rows': [[cell.text for cell in row.cells] for row in shape.table.rows]}


def _read_word(path: Path, section: str, start: int, end: int | None) -> dict:
    document = Document(str(path))
    if section == 'paragraphs':
        paragraphs = document.paragraphs
        indices, next_start = _range(len(paragraphs), start, end)
        items = [{'index': index, 'text': paragraphs[index - 1].text} for index in indices]
        return {'count': len(paragraphs), 'items': items, 'next_start': next_start}
    tables = document.tables
    indices, next_start = _range(len(tables), start, end)
    items = [{'index': index, 'rows': [[cell.text for cell in row.cells] for row in tables[index - 1].rows]}
             for index in indices]
    return {'count': len(tables), 'items': items, 'next_start': next_start}


def _workbook_value(value):
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, ArrayFormula):
        return value.text
    if isinstance(value, DataTableFormula):
        return dict(value)
    return value


def _read_workbook(path: Path, sheet: str | None, start: int, end: int | None,
                   start_column: int, end_column: int | None) -> dict:
    with closing(load_workbook(path, read_only=True, data_only=False, keep_links=False)) as book:
        names = [page.title for page in book.worksheets]
        if not names or (sheet is not None and sheet not in names):
            raise ToolException('未找到指定工作表。可用工作表：' + '、'.join(names))
        page = book[sheet or names[0]]
        if page.max_row is None or page.max_column is None:
            page.calculate_dimension(force=True)
        count = page.max_row or 0
        columns = page.max_column or 0
        if start_column < 1 or start_column > max(columns, 1) or (
            end_column is not None and (end_column < start_column or end_column - start_column >= MAX_READ_COLUMNS)
        ):
            raise ToolException(f'列号从 1 开始，每次最多读取 {MAX_READ_COLUMNS} 列。')
        last_column = min(columns, end_column if end_column is not None else start_column + MAX_READ_COLUMNS - 1)
        indices, next_start = _range(count, start, end)
        values = page.iter_rows(
            min_row=indices.start, max_row=indices.stop - 1,
            min_col=start_column, max_col=last_column, values_only=True,
        ) if indices and last_column else ()
        return {
            'sheets': names, 'sheet': page.title, 'count': count, 'column_count': columns,
            'start_column': start_column, 'end_column': last_column, 'next_start': next_start,
            'next_column': last_column + 1 if end_column is None and 0 < last_column < columns else None,
            'items': [{'index': index, 'values': [_workbook_value(value) for value in row]}
                      for index, row in zip(indices, values)],
        }


@tool
def read_document(
    file_path: str, start: int = 1, end: int | None = None,
    section: Literal['paragraphs', 'tables'] = 'paragraphs', sheet: str | None = None,
    start_column: int = 1, end_column: int | None = None,
) -> dict:
    """按范围读取当前工作区的 PDF、PPTX、DOCX 或 XLSX。

    start、end 都从 1 开始并包含两端。PDF 对应页，PPTX 对应幻灯片，
    DOCX 通过 section 选择正文段落或表格，XLSX 对应工作表行。
    XLSX 可用 sheet 指定表名，用 start_column、end_column 指定列号（从 1 开始）。
    每次最多取 25 项、30 列，可用 next_start 或 next_column 分批继续。
    """
    try:
        path = _document_path(get_workspace_root(), file_path)
        if not path.is_file() or path.stat().st_size > MAX_PREVIEW_BYTES:
            raise ToolException('文件不存在或超过 25 MB。请核对当前会话的文件路径。')
        extension = path.suffix.lower()
        if extension == '.pdf':
            with pdf_lock, PdfDocument(path) as document:
                count = len(document)
                indices, next_start = _range(count, start, end)
                items = []
                for index in indices:
                    with closing(document[index - 1]) as page, closing(page.get_textpage()) as text:
                        items.append({'index': index, 'text': text.get_text_bounded().replace('\r\n', '\n')})
        else:
            with ZipFile(path) as archive:
                if sum(entry.file_size for entry in archive.infolist()) > MAX_ARCHIVE_BYTES:
                    raise ToolException('文档解包后超过 64 MB。请分拆文件后读取。')
            if extension == '.xlsx':
                return _read_workbook(path, sheet, start, end, start_column, end_column)
            if extension == '.pptx':
                slides = Presentation(str(path)).slides
                count = len(slides)
                indices, next_start = _range(count, start, end)
                items = [{'index': index, 'blocks': list(_slide_blocks(slides[index - 1].shapes))}
                         for index in indices]
            else:
                return _read_word(path, section, start, end)
        return {'count': count, 'items': items, 'next_start': next_start}
    except ToolException:
        raise
    except Exception as exc:
        logger.info('Document read failed (%s)', type(exc).__name__)
        raise ToolException('读取失败，请检查文件格式、密码保护和文档完整性。') from exc


def _write_pdf(path: Path, title: str, paragraphs: list[str]) -> None:
    font = 'Helvetica' if all(text.isascii() for text in [title, *paragraphs]) else 'STSong-Light'
    if font == 'STSong-Light':
        pdfmetrics.registerFont(UnicodeCIDFont(font))
    heading = ParagraphStyle('title', fontName=font, fontSize=20, leading=26, spaceAfter=16, wordWrap='CJK')
    body = ParagraphStyle('body', fontName=font, fontSize=11, leading=16, spaceAfter=10, wordWrap='CJK')
    story = [Paragraph(escape(text).replace('\n', '<br/>'), style)
             for text, style in [(title, heading), *((p, body) for p in paragraphs)] if text]
    SimpleDocTemplate(str(path), title=title).build(story)


def _write_word(path: Path, title: str, paragraphs: list[str], tables: list[Rows]) -> None:
    document = Document()
    if title:
        document.add_heading(title, level=0)
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    for rows in tables:
        table = document.add_table(rows=0, cols=max(map(len, rows)), style='Table Grid')
        for row in rows:
            for cell, value in zip(table.add_row().cells, row):
                cell.text = '' if value is None else str(value)
    document.save(str(path))


def _write_slides(path: Path, slides: list[Slide]) -> None:
    deck = Presentation()
    for item in slides:
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        title = slide.shapes.title
        if title is not None:
            title.text = item.title
        body = slide.placeholders[1].text_frame
        for index, text in enumerate(item.bullets):
            paragraph = body.add_paragraph() if index else body.paragraphs[0]
            paragraph.text = text
    deck.save(str(path))


def _write_workbook(path: Path, worksheets: list[Worksheet]) -> None:
    names = [sheet.name.casefold() for sheet in worksheets]
    if len(set(names)) != len(names) or any(
        any(char in '/\\?*[]:' for char in sheet.name) or sheet.name.startswith("'") or sheet.name.endswith("'")
        for sheet in worksheets
    ):
        raise ToolException('工作表名称必须有效且互不重复。')
    book = Workbook()
    default = book.active
    if default is not None:
        book.remove(default)
    for item in worksheets:
        sheet = book.create_sheet(item.name)
        for row_index, row in enumerate(item.rows, 1):
            for column_index, value in enumerate(row, 1):
                cell = sheet.cell(row_index, column_index, value)
                if isinstance(value, str):
                    cell.data_type = 's'
    book.save(path)


@tool
def create_document(
    file_path: str, title: Annotated[str, Field(max_length=200)] = '',
    paragraphs: Annotated[list[Text], Field(max_length=200)] | None = None,
    tables: Annotated[list[Rows], Field(max_length=10)] | None = None,
    slides: Annotated[list[Slide], Field(max_length=100)] | None = None,
    worksheets: Annotated[list[Worksheet], Field(max_length=16)] | None = None,
) -> str:
    """在工作区创建基础文档并返回可交付路径。使用一个带目标扩展名的新文件名。

    PDF 填 title 或 paragraphs，DOCX 还可附带 tables（每张表用二维数组）。
    PPTX 填 slides（每页有 title 和可选 bullets）。
    XLSX 填 worksheets（每张有 name 和二维 rows，字符串按文本写入）。
    """
    try:
        root = get_workspace_root()
        path = _document_path(root, file_path)
        if not is_artifact_path(path.relative_to(root)):
            raise ToolException('请使用会话工作区中的可交付文件路径。')
        extension = path.suffix.lower()
        if extension == '.pdf':
            if (not title and not paragraphs) or tables or slides or worksheets:
                raise ToolException('PDF 需要填写 title 或 paragraphs。')
            write = partial(_write_pdf, title=title, paragraphs=paragraphs or [])
        elif extension == '.docx':
            if (not title and not paragraphs and not tables) or slides or worksheets:
                raise ToolException('DOCX 需要填写 title、paragraphs 或 tables。')
            write = partial(_write_word, title=title, paragraphs=paragraphs or [], tables=tables or [])
        elif extension == '.pptx':
            if not slides or title or paragraphs or tables or worksheets:
                raise ToolException('PPTX 需要填写 slides，每页含 title 和可选的 bullets。')
            write = partial(_write_slides, slides=slides)
        else:
            if not worksheets or title or paragraphs or tables or slides:
                raise ToolException('XLSX 需要填写 worksheets，每张表含 name 和 rows。')
            write = partial(_write_workbook, worksheets=worksheets)
        tabular_data = [*(tables or []), *(item.rows for item in worksheets or [])]
        if sum(len(row) for rows in tabular_data for row in rows) > 50_000:
            raise ToolException('基础文档最多支持 50,000 个单元格。请分拆数据。')
        if path.exists():
            raise ToolException('目标文件已存在，请使用新的文件名。')
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, prefix='.', suffix=extension, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            write(temporary)
            if temporary.stat().st_size > MAX_PREVIEW_BYTES:
                raise ToolException('生成的文档超过 25 MB，请分拆内容。')
            path.hardlink_to(temporary)
        finally:
            temporary.unlink(missing_ok=True)
        return workspace_path(path, root)
    except FileExistsError as exc:
        raise ToolException('目标文件已存在，请使用新的文件名。') from exc
    except ToolException:
        raise
    except Exception as exc:
        logger.info('Document creation failed (%s)', type(exc).__name__)
        raise ToolException('生成失败，请检查文件名和文档内容。') from exc


read_document.handle_tool_error = True
create_document.handle_tool_error = True
