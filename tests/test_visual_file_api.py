from io import BytesIO
from os import getenv
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.styles import PatternFill
from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from api.files import resolve_file, router
from core import agent_setting as config


def office_samples(directory: Path) -> dict[str, Path]:
    paths = {extension: directory / f'layout.{extension}' for extension in ('docx', 'pptx', 'xlsx')}
    word = Document()
    word.add_heading('Regional sales report', 0)
    word.add_paragraph('The first page contains a summary of the quarter.')
    word.add_page_break()
    word.add_heading('Regional details', 1)
    table = word.add_table(rows=2, cols=2, style='Table Grid')
    for cell, text in zip((cell for row in table.rows for cell in row.cells), ('Region', 'Sales', 'East', '128,000')):
        cell.text = text
    word.save(paths['docx'])

    deck = Presentation()
    for title, color in (('Regional overview', (27, 65, 112)), ('Regional results', (60, 105, 50))):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = RGBColor(*color)
        slide.shapes.title.text = title
        slide.shapes.title.text_frame.paragraphs[0].runs[0].font.color.rgb = RGBColor(255, 255, 255)
    sales = CategoryChartData()
    sales.categories = ['East', 'South']
    sales.add_series('Sales', (128000, 110000))
    deck.slides[1].shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED,
                                  Inches(1), Inches(2.1), Inches(8), Inches(4.2), sales)
    deck.save(paths['pptx'])

    book = Workbook()
    notes = book.active
    notes.title = 'Notes'
    notes['A1'] = 'Outside the requested sheet'
    notes['A1'].fill = PatternFill('solid', fgColor='FF0000')
    sheet = book.create_sheet('Sales')
    for row in [('Region', 'Sales'), ('East', 128000), ('South', 110000)]:
        sheet.append(row)
    sheet['A8'] = 'Included in the print area'
    sheet['A8'].fill = PatternFill('solid', fgColor='00FF00')
    sheet['A30'] = 'Outside the print area'
    sheet['A30'].fill = PatternFill('solid', fgColor='FF0000')
    sheet.print_area = 'A1:D10'
    for title, anchor in (('Sales by region', 'F2'), ('Quarterly overview', 'F20')):
        chart = BarChart()
        chart.title = title
        chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=3), titles_from_data=True)
        chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=3))
        sheet.add_chart(chart, anchor)
    book.save(paths['xlsx'])
    return paths


class VisualFileApiTest(TestCase):
    def client_for(self, path: Path):
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[resolve_file] = lambda: (path, path.name)
        client = self.enterContext(TestClient(app))
        return client, f'/api/sessions/{uuid4()}/files/{uuid4()}/preview'

    def test_pdf_thumbnail_and_explicit_screenshot_download(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        pdf_path = directory / 'report.pdf'
        with Image.new('RGB', (640, 500), 'red') as first, Image.new('RGB', (640, 500), 'blue') as second:
            first.save(pdf_path, save_all=True, append_images=[second])
        client, url = self.client_for(pdf_path)

        thumbnail = client.get(url, params={'page': 1, 'thumbnail': True})
        screenshot = client.get(url, params={'page': 1, 'download': True})
        self.assertEqual(200, thumbnail.status_code)
        self.assertEqual(200, screenshot.status_code)
        self.assertIn('attachment; filename="report-page-2.png"', screenshot.headers['content-disposition'])
        self.assertEqual('2', thumbnail.headers['X-CloudPivot-PDF-Pages'])
        with Image.open(BytesIO(thumbnail.content)) as small, Image.open(BytesIO(screenshot.content)) as large:
            self.assertLessEqual(max(small.size), 320)
            self.assertGreater(large.width, small.width)
            red, _, blue = small.getpixel((30, 30))
            self.assertGreater(blue, red)
        self.assertEqual(screenshot.content, client.get(url, params={'page': 1}).content)

    @skipUnless(getenv('CLOUDPIVOT_TEST_DOCUMENT_IMAGE'), '需要构建含 LibreOffice 的 Linux 文档镜像')
    def test_office_previews_preserve_pages_charts_and_defined_print_area(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        samples = office_samples(directory)
        self.enterContext(patch.object(config, 'DOCUMENT_IMAGE', getenv('CLOUDPIVOT_TEST_DOCUMENT_IMAGE')))
        for extension in ('docx', 'pptx'):
            with self.subTest(extension=extension):
                client, url = self.client_for(samples[extension])
                first = client.get(url)
                second = client.get(url, params={'page': 1})
                for result in (first, second):
                    self.assertEqual(200, result.status_code, result.text[:200])
                    self.assertEqual('2', result.headers['X-CloudPivot-PDF-Pages'])
                self.assertNotEqual(first.content, second.content)
                self.assertEqual(second.content, client.get(url, params={'page': 1, 'download': True}).content)
                with patch('content.document_visuals.run_document_container', side_effect=AssertionError('unexpected conversion')):
                    thumbnail = client.get(url, params={'page': 1, 'thumbnail': True})
                    self.assertEqual(200, thumbnail.status_code, thumbnail.text[:200])
                if extension == 'pptx':
                    with Image.open(BytesIO(second.content)) as slide:
                        self.assertEqual((60, 105, 50), slide.getpixel((20, 20))[:3])

        client, url = self.client_for(samples['xlsx'])
        self.assertEqual([['Region', 'Sales'], ['East', 128000]], client.get(url, params={'sheet': 1}).json()['rows'][:2])
        chart = client.get(url, params={'sheet': 1, 'view': 'chart'})
        self.assertEqual(200, chart.status_code, chart.text[:200])
        self.assertEqual('2', chart.headers['X-CloudPivot-PDF-Pages'])
        with Image.open(BytesIO(chart.content)) as chart_image:
            self.assertGreater(len(chart_image.convert('RGB').getcolors(chart_image.width * chart_image.height)), 10)
        self.assertNotEqual(chart.content, client.get(url, params={'sheet': 1, 'view': 'chart', 'page': 1}).content)

        print_area = client.get(url, params={'sheet': 1, 'view': 'print'})
        self.assertEqual(200, print_area.status_code, print_area.text[:200])
        self.assertEqual('1', print_area.headers['X-CloudPivot-PDF-Pages'])
        with Image.open(BytesIO(print_area.content)) as printed:
            pixels = printed.convert('RGB').getcolors(printed.width * printed.height)
            self.assertTrue(any(color == (0, 255, 0) for _, color in pixels))
            self.assertFalse(any(color == (255, 0, 0) for _, color in pixels))
        absent = client.get(url, params={'sheet': 0, 'view': 'print'})
        self.assertEqual(422, absent.status_code, absent.text)
        self.assertIn('没有已定义的打印区域', absent.json()['detail'])
