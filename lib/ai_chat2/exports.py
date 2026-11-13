# -*- coding: utf-8 -*-
# /Users/macmini2025/projects/text_studio_project/
# text_studio_app/lib/ai_chat2/exports.py
# ============================================================
# 会話を往復単位でWord・PDFへ出力する．
# 見出し・太字・リンクを整形し，PDFには日本語フォントを埋め込む．
# ============================================================
import os
import re
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape, quoteattr
from lib.ai_chat2.jobs import answer_models, document_contexts, document_name


# ============================================================
# 安全なHTTPリンクとMarkdownのインライン要素を読み取る
# URL中の括弧を数え，太字・リンクの記号を本文へ残さない
# ============================================================
def _safe_url(url):
    try:
        return urlsplit(url).scheme.lower() in ('http', 'https') and bool(urlsplit(url).netloc)
    except ValueError:
        return False


def _inline(text):
    i = 0
    bold = False
    while i < len(text):
        if text.startswith('**', i):
            bold = not bold
            i += 2
            continue
        match = re.match(r'\[([^\]]+)\]\((https?://)', text[i:])
        if match:
            start = i + match.end() - len(match.group(2))
            end, depth = start, 1
            while end < len(text):
                if text[end] == '(':
                    depth += 1
                elif text[end] == ')':
                    depth -= 1
                    if depth == 0:
                        break
                end += 1
            if depth == 0 and _safe_url(text[start:end]):
                yield match.group(1), text[start:end], bold
                i = end + 1
                continue
        match = re.match(r'https?://[^\s<>]+', text[i:])
        if match:
            url = match.group().rstrip('。，．、,;）')
            # Markdown以外の括弧に囲まれたURLの閉じ括弧を除く．
            while url.endswith(')') and url.count(')') > url.count('('):
                url = url[:-1]
            if _safe_url(url):
                yield url, url, bold
                i += len(url)
                continue
        end = i + 1
        while end < len(text) and not text.startswith(('**', '[', 'http://', 'https://'), end):
            end += 1
        yield text[i:end], None, bold
        i = end


# ============================================================
# 会話を往復単位で並べ，表示番号と区切りを付ける
# 前提文書・会話本文・出典の情報は保存内容から引き継ぐ
# ============================================================
def sections(job):
    yield job['title'], 'title'
    models = answer_models(job)
    providers = {'openai': 'OpenAI', 'azure': 'Azure OpenAI', 'gemini': 'Gemini'}
    model_labels = [
        f'{providers.get(provider, provider)} / {model}' if provider else model
        for provider, model in models
    ]
    if model_labels:
        yield '使用モデル：' + '、'.join(dict.fromkeys(model_labels)), 'metadata'
    documents = document_contexts(job)
    if documents:
        # 出力は保存内容全体を保管するため，未選択の資料も状態を付けて載せる．
        # 現在の選択状態であり，過去の全回答で使用したと断定しない．
        yield 'セット済みの前提文書（出力時の選択状態）', 'heading'
        for document in documents:
            status = '選択中' if document['enabled'] else '未選択'
            yield document_name(document) + ' ／ ' + status, 'subheading'
            if (document.get('meta') or {}).get('truncated'):
                yield '先頭部分のみ保存されています（読込み時の文字数上限による省略）。', 'metadata'
            yield document['text'], 'body'
    turn = 0
    answer_index = 0
    for message in job['messages']:
        role = message['role']
        if role == 'user':
            if turn:
                yield '', 'separator'
            turn += 1
        label = {'user': 'ユーザーの質問', 'assistant': 'AIの回答', 'system': 'システム'}[role]
        yield f'{max(turn, 1)}．{label}', 'heading'
        if role == 'assistant':
            yield '使用モデル：' + model_labels[answer_index], 'metadata'
            answer_index += 1
        yield message['content'], 'body'
        search = message.get('search') or {}
        if not search.get('sources_in_text') and search.get('sources'):
            yield '主な参考URL', 'subheading'
            for number, source in enumerate(search['sources'], 1):
                yield f"{number}．{source.get('title', '')}\n{source.get('url', '')}", 'body'


# ============================================================
# 本文の見出しと段落を判定する
# 空行は余白情報として保持し，参考URLの一覧内では詰めて表示する
# ============================================================
def _blocks(job):
    for text, kind in sections(job):
        if kind != 'body':
            yield text, kind, False, False
            continue
        gap, references = False, False
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                gap = True
                continue
            heading = re.match(r'^#{1,6}\s+(.+)', line)
            strong = re.fullmatch(r'\*\*(.+?)\*\*', line)
            if heading or strong:
                line = (heading or strong).group(1)
                references = '参考URL' in line or '出典URL' in line
                yield line, 'subheading', True, references
            else:
                yield line, 'body', gap and not references, references
            gap = False


# ============================================================
# Wordの本文とハイパーリンクを描画する
# リンク先は外部リレーションとして登録し，クリック可能にする
# ============================================================
def _word_inline(paragraph, text):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.opc.constants import RELATIONSHIP_TYPE
    for label, url, bold in _inline(text):
        if url:
            link = OxmlElement('w:hyperlink')
            link.set(qn('r:id'), paragraph.part.relate_to(url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True))
            run = OxmlElement('w:r')
            properties = OxmlElement('w:rPr')
            color = OxmlElement('w:color')
            color.set(qn('w:val'), '0563C1')
            properties.append(color)
            underline = OxmlElement('w:u')
            underline.set(qn('w:val'), 'single')
            properties.append(underline)
            if bold:
                properties.append(OxmlElement('w:b'))
            run.append(properties)
            value = OxmlElement('w:t')
            value.text = label
            run.append(value)
            link.append(run)
            paragraph._p.append(link)
        else:
            paragraph.add_run(label).bold = bold


# ============================================================
# Wordを生成する
# 本文とURLはコンパクトにし，見出し前と往復の境界に余白を確保する
# ============================================================
def make_docx(job):
    from docx import Document
    from docx.shared import Pt, Cm, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    document = Document()
    section = document.sections[0]
    section.top_margin = section.bottom_margin = Cm(2)
    for name, size in [('Normal', 10.5), ('Title', 17), ('Heading 2', 12), ('Heading 3', 11)]:
        style = document.styles[name]
        style.font.name = 'Yu Gothic'
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.element.get_or_add_rPr().get_or_add_rFonts().set(qn('w:eastAsia'), 'Yu Gothic')
        style.paragraph_format.space_before = Pt(0 if name == 'Normal' else 8)
        style.paragraph_format.space_after = Pt(3)
        style.paragraph_format.line_spacing = 1.15
    for text, kind, gap, references in _blocks(job):
        if kind == 'separator':
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.space_before = Pt(7)
            paragraph.paragraph_format.space_after = Pt(7)
            paragraph.paragraph_format.line_spacing = Pt(1)
            paragraph.paragraph_format.keep_with_next = True
            borders = OxmlElement('w:pBdr')
            border = OxmlElement('w:bottom')
            for key, value in [('val', 'single'), ('sz', '6'), ('color', 'B8B8B8')]:
                border.set(qn('w:' + key), value)
            borders.append(border)
            paragraph._p.get_or_add_pPr().append(borders)
            continue
        style = {'title': 'Title', 'heading': 'Heading 2', 'subheading': 'Heading 3'}.get(kind, 'Normal')
        paragraph = document.add_paragraph(style=style)
        if kind == 'body':
            paragraph.paragraph_format.space_before = Pt(4 if gap else 0)
            paragraph.paragraph_format.space_after = Pt(1 if references else 3)
        _word_inline(paragraph, text)
        if kind == 'metadata':
            paragraph.paragraph_format.keep_with_next = True
            paragraph.paragraph_format.space_before = Pt(0)
            paragraph.paragraph_format.space_after = Pt(4)
            for run in paragraph.runs:
                run.font.size = Pt(9)
                run.font.color.rgb = RGBColor(80, 80, 80)
    out = BytesIO()
    document.save(out)
    return out.getvalue()


# ============================================================
# PDFに日本語・韓国語・欧文用の通常字体と太字を登録する
# 使用したフォントを埋め込み，閲覧する端末のフォントに依存させない
# ============================================================
def _pdf_font():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    fonts_dir = Path(__file__).resolve().parent / 'fonts'
    for family in ('NotoSans', 'NotoSansJP', 'NotoSansKR'):
        for weight in ('Regular', 'Bold'):
            path = fonts_dir / f'{family}-{weight}.ttf'
            if not path.is_file():
                raise RuntimeError(f'PDF用フォントがありません：{path.name}．fontsフォルダーもコピーしてください．')
            name = 'AIChat' + family + ('-Bold' if weight == 'Bold' else '')
            pdfmetrics.registerFont(TTFont(name, str(path)))
        name = 'AIChat' + family
        pdfmetrics.registerFontFamily(
            name, normal=name, bold=name + '-Bold',
            italic=name, boldItalic=name + '-Bold')
    return 'AIChatNotoSansJP'


# ============================================================
# 文字ごとに字形の有無を確認し，同じフォントの連続文字をまとめる
# 未収録文字は文字コードを通知し，文字化けしたPDFを出力しない
# ============================================================
def _pdf_font_runs(text, bold=False):
    import unicodedata
    from reportlab.pdfbase import pdfmetrics
    suffix = '-Bold' if bold else ''
    names = ['AIChat' + family + suffix
             for family in ('NotoSans', 'NotoSansJP', 'NotoSansKR')]
    maps = [(name, pdfmetrics.getFont(name).face.charToGlyph) for name in names]
    runs, missing = [], []
    for char in unicodedata.normalize('NFC', text):
        name = next((name for name, cmap in maps if cmap.get(ord(char), 0)), None)
        if name is None:
            if char not in missing:
                missing.append(char)
            continue
        if runs and runs[-1][0] == name:
            runs[-1] = (name, runs[-1][1] + char)
        else:
            runs.append((name, char))
    if missing:
        details = '，'.join(f'{char!r} (U+{ord(char):04X})' for char in missing[:12])
        raise RuntimeError('PDF用フォントで表示できない文字があります：' + details
                           + '．対応するフォントの追加が必要です．')
    return runs


# ============================================================
# フォントを文字単位で補完し，太字とHTTPリンクを整形する
# 本文をエスケープし，日本語・ハングル・欧文・キリル文字の混在に対応する
# ============================================================
def _pdf_inline(text, heading_bold=False):
    parts = []
    for label, url, bold in _inline(text):
        value = ''.join('<font name=' + quoteattr(name) + '>' + escape(run) + '</font>'
                        for name, run in _pdf_font_runs(label, bold or heading_bold))
        if url:
            value = '<link href=' + quoteattr(url) + ' color="#0563C1"><u>' + value + '</u></link>'
        parts.append(value)
    return ''.join(parts)


# ============================================================
# PDFを生成する
# 日本語フォントを埋め込み，往復の区切り線と段落余白を付ける
# ============================================================
def make_pdf(job):
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, HRFlowable
    font = _pdf_font()
    styles = {}
    for kind, size in [('title', 17), ('heading', 12), ('subheading', 11), ('body', 10), ('metadata', 9)]:
        plain = kind in ('body', 'metadata')
        styles[kind] = ParagraphStyle(kind, fontName=font if plain else font + '-Bold', fontSize=size,
            leading=size * 1.35, wordWrap='CJK', splitLongWords=True,
            textColor=colors.HexColor('#505050') if kind == 'metadata' else colors.black,
            spaceBefore=0 if plain else 8,
            spaceAfter=4 if kind != 'body' else 3, keepWithNext=kind != 'body')
    story = []
    for text, kind, gap, references in _blocks(job):
        if kind == 'separator':
            divider = HRFlowable(width='100%', thickness=0.6, color=colors.HexColor('#B8B8B8'),
                                 spaceBefore=9, spaceAfter=9)
            divider.keepWithNext = True
            story.append(divider)
            continue
        style = styles[kind]
        if kind == 'body':
            style = ParagraphStyle('body_item', parent=style,
                spaceBefore=4 if gap else 0, spaceAfter=1 if references else 3)
        story.append(Paragraph(_pdf_inline(text, heading_bold=kind not in ('body', 'metadata')), style))
    if not story:
        story.append(Spacer(1, 1))
    out = BytesIO()
    SimpleDocTemplate(out, pagesize=A4, leftMargin=45, rightMargin=45,
        topMargin=42, bottomMargin=42, title=job['title']).build(story)
    return out.getvalue()
