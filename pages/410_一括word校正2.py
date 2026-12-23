"""Word校正 v2。文書構造をセッション内で読み取り、同じ文書を通して校正する。"""
from __future__ import annotations

import hashlib
from html import escape
from io import BytesIO
from pathlib import Path
import re
import sys

import streamlit as st

APP_DIR = Path(__file__).resolve().parents[1]
PROJECTS_ROOT = APP_DIR.parents[1]
PAGE_NAME = Path(__file__).stem
for directory in (PROJECTS_ROOT, APP_DIR.parent, APP_DIR):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

from common_lib.ai.costs.fx import get_default_usd_jpy
from common_lib.ai.models import DEFAULT_TEXT_MODEL_KEY, TEXT_MODEL_CATALOG
from common_lib.ui.help_expander import render_themed_help_expander
from common_lib.ui.input_source import render_input_source
from common_lib.ui.intro_panel import render_info_card_bullets_compact_custom
from common_lib.ui.model_picker import render_text_model_picker
from common_lib.ui.page_header import render_standard_page_header
from lib.bulk_word_proofreading.word_proofreading_prompts import (
    WORD_PROOFREADING_MODE_DEFS, WORD_PROOFREADING_DEFAULT_MODE,
    WORD_ANALYSIS_PROMPT, WORD_COMMON_PROMPT, build_word_system_prompt,
    get_word_analyze_instruction,
)
from lib.proofreading.capacity_proof import Job, Part, Planner
from lib.proofreading.report_builders import build_policy_docx_bytes, build_policy_pdf_bytes
from lib.proofreading.ui_utils import inject_proof_table_css, md_table_to_html

st.set_page_config(page_title="Text Studio / Word校正 v2", page_icon="📄", layout="wide")
sub, theme, _, _settings = render_standard_page_header(
    st_module=st, projects_root=PROJECTS_ROOT, app_dir=APP_DIR, app_name=APP_DIR.name,
    page_name=PAGE_NAME, title="📄 Word校正 v2",
    subtitle_text="Wordの本文・見出し・表を読み取り，AIの指摘箇所を原文上で黄色く表示します．",
    default_banner_key="navy_dark",
)
try:
    from docx import Document
    from lib.word_analysis.intermediate_text import build_intermediate_text
except ImportError as exc:
    st.error(f"Wordの読み込みに必要なライブラリを確認してください．{exc}")
    st.stop()


def render_help():
    render_info_card_bullets_compact_custom(
        title="使い方", items=[
            ("①", "Wordファイル（.docx）をパソコンまたはInboxから選び，読み込みます．"),
            ("②", "プレビューを確認し，<b>「Word校正」</b>を押します．長い文書は必要に応じて自動分割し，結果を一つにまとめます．"),
            ("③", "「校正方針」の表と「校正箇所の確認」で，指摘内容と黄色く表示された原文を見比べます．"),
            ("④", "校正結果をPDFまたはWordで保存します．元のファイルは変更しません．"),
            ("⚠️", "文章をAIに送信します．個人情報や機密情報を含む文書は使用しないでください．"),
        ],
    )
    render_themed_help_expander(
        expander_key=f"{PAGE_NAME}__help", expander_title="📌 詳細説明（クリックで展開）",
        theme=theme, expanded=False, tabs=[
            ("Wordの読み取り", """
本文と表を文書の順に読み取ります．標準では，認識した見出しや表の範囲に目印を付けます．
表の各行は角括弧で囲み，横方向に結合したセルの続きは「同左」で示します．
行番号はプレビューの通し番号です．Wordのページ番号や印刷時の行番号とは異なります．

図の画像内の文字や，テキストボックスなど一部の内容は読み取れない場合があります．
校正したい箇所がプレビューに含まれるか確認してください．

「Wordの読み取り設定」で簡素・標準・詳細を選べます．簡素は見出しの目印を省き，
詳細は見出し番号や表の構造を詳しく表示します．通常は標準をお使いください．
"""),
            ("校正モード", """
- **通常校正**　誤字・脱字，助詞，主語と述語の対応，語順や文体などを確認します．
- **簡易校正**　明らかな誤りを中心に確認します．
- **厳格校正**　冗長な表現や用語の使い方なども詳しく確認します．

重要度は0～10で，大きいほど修正の必要性が高いというAIの判断です．
通常は4以上，簡易は5以上を指摘するように指示します．厳格では下限を設けません．
修正案は原文と照らしてご判断ください．
"""),
            ("原文のハイライト", """
「校正方針」の行番号と原文を使い，該当する行で一致する文字を黄色く表示します．
長い文書を分けて校正した場合も，最初のプレビューと同じ行番号で確認できます．

同じ行に同じ表現が複数ある場合は，複数箇所が黄色くなることがあります．
AIが原文を省略するなどして一致しなかった指摘は，校正方針の表でご確認ください．

黄色の表示は画面での確認用です．ダウンロードするPDF・Wordには行番号付き原文と校正方針を保存します．
"""),
            ("長文・再開・保存", """
選択したモデルの容量に応じて，全文が収まれば一度に校正します．長い場合は見出しや表の位置を考慮して分けます．
各部分に同じ指示を適用し，指摘を元の行番号順にまとめます．分割をまたぐ内容は見落とす場合があります．

入力や回答が上限に達した場合は，該当部分をさらに分けて再試行します．再試行にも料金が発生する場合があります．
中断したときは，同じ画面で文書と校正条件を変えずに再実行すると，未完了部分から再開できます．
画面の再読み込みや設定の変更で途中の結果が失われることがあります．

校正用のテキストファイルを別途作成・保存する必要はありません．
レポートには行番号付き原文と校正方針が入ります．保存形式だけを変更してもAIは再実行されません．
"""),
        ],
    )


def _clean_policy_original_text(value: str) -> str:
    # ------------------------------------------------------------
    # 「原文」セルを照合しやすい形へ整える
    # ------------------------------------------------------------
    s = str(value or "").strip()

    if not s:
        return ""

    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = s.replace("&nbsp;", " ")

    # Markdownのコード記号・引用符を軽く除去
    s = s.strip("`")
    s = s.strip()

    quote_pairs = (
        ("「", "」"),
        ("『", "』"),
        ('"', '"'),
        ("“", "”"),
        ("‘", "’"),
    )

    for left, right in quote_pairs:
        if s.startswith(left) and s.endswith(right) and len(s) >= 2:
            s = s[len(left):]
            s = s[:-len(right)]
            s = s.strip()
            break

    return s


def _highlight_line_html(
    line_text: str,
    targets: list[str],
) -> tuple[str, int]:
    # ------------------------------------------------------------
    # 1行の原文中で校正対象文字列だけをハイライトする
    # ------------------------------------------------------------
    text = str(line_text or "")

    if not targets:
        return escape(text), 0

    ranges: list[tuple[int, int]] = []

    # 長い文字列から先に探す
    for target in sorted(
        {str(x) for x in targets if str(x)},
        key=len,
        reverse=True,
    ):
        start = 0

        while True:
            index = text.find(target, start)

            if index < 0:
                break

            ranges.append(
                (
                    index,
                    index + len(target),
                )
            )
            start = index + max(len(target), 1)

    if not ranges:
        return escape(text), 0

    # 重複・隣接範囲を統合
    ranges.sort()

    merged: list[list[int]] = []

    for start, end in ranges:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(
                merged[-1][1],
                end,
            )

    parts: list[str] = []
    cursor = 0

    for start, end in merged:
        parts.append(
            escape(text[cursor:start])
        )
        parts.append(
            '<mark class="proof-highlight">'
            + escape(text[start:end])
            + "</mark>"
        )
        cursor = end

    parts.append(
        escape(text[cursor:])
    )

    return "".join(parts), len(merged)


def render_highlights(text, rows):
    """統合後の指摘を元の通し行番号で照合する。表の再解析やAIの再実行は不要。"""
    lines = text.split("\n")
    targets = {}
    missing = 0
    for number, row in rows:
        # Job.rows は行番号が検証された5列の表。3列目が原文。
        original = row.split("|")[3].strip()
        line = lines[number - 1]
        if original not in line:
            original = _clean_policy_original_text(original)
        if original and original in line:
            targets.setdefault(number, set()).add(original)
        else:
            missing += 1

    st.subheader("校正箇所の確認")
    st.caption("「校正方針」の原文と一致した箇所を黄色く表示します．")
    if missing:
        st.caption(f"原文と照合できなかった指摘が{missing}件あります．校正方針の表をご確認ください．")
    rendered_lines = []
    for number, line in enumerate(lines, 1):
        body, _ = _highlight_line_html(line, list(targets.get(number, ())))
        rendered_lines.append(f'<span class="proof-line-number">[{number:04d}]</span> {body}')

    st.markdown(
        """
<style>
.proof-highlight-preview {
    border: 1px solid rgba(128, 128, 128, 0.35);
    border-radius: 6px;
    padding: 12px 14px;
    max-height: 420px;
    overflow-y: auto;
    background: rgba(128, 128, 128, 0.04);
    font-family:
        SFMono-Regular,
        Consolas,
        "Liberation Mono",
        Menlo,
        monospace;
    font-size: 0.90rem;
    line-height: 1.55;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
}
.proof-line-number {
    color: #777;
    user-select: none;
}
.proof-highlight {
    background: #fff59d;
    color: #242424;
    padding: 0 1px;
    border-radius: 2px;
}
</style>
        """,
        unsafe_allow_html=True,
    )

    st.markdown(
        '<div class="proof-highlight-preview">'
        + "<br>".join(rendered_lines)
        + "</div>",
        unsafe_allow_html=True,
    )


def gemini_available():
    try:
        from google import genai  # noqa: F401
        return True
    except ImportError:
        return False


BLOCK = re.compile(
    r"^(?:<ここから(表|見出し|図)>\n.*?^<ここまで\1>|=== TABLE .*?^=== END_TABLE ===)(?:\n|$)",
    re.MULTILINE | re.DOTALL,
)


def word_parts(planner, original, size):
    """共通の均等分割の境界が表内なら、両側が収まる範囲で表の前後へ移す。"""
    parts = planner.plan(original, size)
    if len(parts) < 2:
        return parts
    blocks = iter(BLOCK.finditer(original.text))
    block = next(blocks, None)
    start = 0
    for i in range(len(parts)-1):
        left, right = parts[i:i+2]
        cut = start + len(left.text)
        end = cut + len(right.text)
        while block and block.end() <= cut:
            block = next(blocks, None)
        if block and block.start() < cut < block.end():
            pair = Part(left.text + right.text, left.first)
            for edge in sorted(block.span(), key=lambda p: abs(p-cut)):
                if start < edge < end:
                    a, b = pair.split(edge-start)
                    if (a.text.strip() and b.text.strip() and
                            max(planner.size(a), planner.size(b)) <= planner.capacity):
                        parts[i:i+2] = [a, b]
                        break
        start += len(parts[i].text)
    return parts


def total(job, key, fmt, unit=""):
    value = job.total(key)
    if value is not None:
        return format(value, fmt) + unit
    known = [r[key] for r in job.records if r.get(key) is not None]
    return format(sum(known), fmt) + unit + "（取得分のみ）" if known else "未取得"


def show_usage(job, model_key):
    st.caption(f"AI呼び出し {len(job.records)}回（再試行を含む）　"
               f"費用 {total(job, 'jpy', ',.2f', '円')} ／ {total(job, 'usd', '.6f', 'ドル')}　"
               f"処理時間 {total(job, 'seconds', '.1f', '秒')}")
    with st.expander("利用実績の詳細"):
        st.caption(f"{model_key}　入力 {total(job, 'input', ',d')} ／ 出力 {total(job, 'output', ',d')} トークン")
        for i, rec in enumerate(job.records, 1):
            st.caption(f"{i}回目　入力 {rec.get('input', '—')} ／ 出力 {rec.get('output', '—')}　費用 {rec.get('jpy', '—')} 円")


def download(work, job, fmt, filename, numbered, model_key, mode, extra):
    st.subheader("③ 校正結果の保存")
    if fmt not in work["reports"]:
        usage = {}
        if job.total("input") is not None and job.total("output") is not None:
            usage = dict(input_tokens=job.total("input"), output_tokens=job.total("output"))
        args = dict(original_numbered_preview=numbered, plan_md=job.table(), model=model_key,
                    mode=mode, extra_prompt=extra, src_name=filename, usage_summary=usage,
                    usd_jpy=float(get_default_usd_jpy().usd_jpy),
                    format_cost_lines=lambda **kw: ["AI利用料金　" + total(job, "jpy", ",.2f", "円")])
        try:
            with st.spinner("校正結果を作成しています…"):
                if fmt == "pdf":
                    for field in ("original_numbered_preview", "plan_md", "extra_prompt", "src_name"):
                        args[field] = escape(args[field], quote=False)
                    data, ext = build_policy_pdf_bytes(**args), ".pdf"
                else:
                    data, ext = build_policy_docx_bytes(**args)
            if not data:
                raise ValueError("ファイルを作成できませんでした．")
            work["reports"][fmt] = (data, ext)
        except Exception as exc:
            st.warning(f"保存形式を変更してお試しください．{exc}")
            return
    data, ext = work["reports"][fmt]
    label, mime = {".pdf": ("PDF", "application/pdf"), ".txt": ("テキスト", "text/plain"),
                   ".docx": ("Word", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}[ext]
    st.download_button(f"{label}として保存", data=data, mime=mime, on_click="ignore",
                       file_name=f"校正結果_{Path(filename).stem}_[{mode}]{ext}")


render_help()
with st.sidebar:
    # 共通モデル選択は切替時にrerunする。先に他のウィジェットを登録して値を保持する。
    model_slot = st.container()
    mode_key = f"{PAGE_NAME}__proof_mode"
    if st.session_state.get(mode_key) not in WORD_PROOFREADING_MODE_DEFS:
        st.session_state[mode_key] = WORD_PROOFREADING_DEFAULT_MODE
    mode = st.radio("校正モード", list(WORD_PROOFREADING_MODE_DEFS), key=mode_key)
    fmt = st.radio("保存形式", ["pdf", "word"], format_func=lambda x: {"pdf":"PDF (.pdf)", "word":"Word (.docx)"}[x],
                   key=f"{PAGE_NAME}__dl_format_radio")
    with st.expander("Wordの読み取り設定"):
        style = st.radio("出力スタイル", ["簡素", "標準", "詳細"], index=1, horizontal=True)
        chapter = st.number_input("先頭の章番号（詳細表示用）", 1, 50, 1)
        merge = st.radio("結合セルの扱い", ["そのまま", "横結合セルを <同左> にする"], index=1)
    details = st.expander("詳細情報（モデルと送信容量）", expanded=False)

with st.expander("追加プロンプトと校正方針（任意）"):
    inputs, instructions = st.tabs(["追加プロンプト", "校正方針"])
    with inputs:
        extra = st.text_area("追加プロンプトを入力", key=f"{PAGE_NAME}__extra",
                             placeholder="例）製品名や固有名詞は原文どおりに保持してください．")
    with instructions:
        st.code(WORD_ANALYSIS_PROMPT + "\n" + get_word_analyze_instruction(mode) + "\n" + WORD_COMMON_PROMPT)

st.subheader("① Wordファイルの設定")
source = render_input_source(
    projects_root=PROJECTS_ROOT, user_sub=sub, page_name=PAGE_NAME,
    key_prefix=f"{PAGE_NAME}__word_input", allowed_sources=["upload", "inbox"],
    upload_types=["docx"], inbox_extensions=["docx"], input_label="入力方法",
    upload_label="Wordファイル（.docx）を選択してください", inbox_page_size=8,
)
with model_slot:
    model_key = render_text_model_picker(
        title="使用モデル", catalog=TEXT_MODEL_CATALOG, session_key=f"{PAGE_NAME}__model_key",
        default_key=DEFAULT_TEXT_MODEL_KEY, page_name=PAGE_NAME, gemini_available=gemini_available(),
    )

system = build_word_system_prompt(mode=mode, extra=extra)
if style == "詳細":
    system += "\nHEADING・TABLE・FIGUREの識別行とJSONの書式は校正対象外です。表の各セルの内容を確認してください。"
try:
    planner = Planner(model_key, system)
except ValueError as exc:
    st.warning(str(exc))
    st.stop()
with details:
    if planner.limits.context_tokens:
        st.caption(f"入出力合計上限　{planner.limits.context_tokens:,}")
    if planner.limits.input_tokens:
        st.caption(f"入力上限　{planner.limits.input_tokens:,}")
    st.caption(f"最大出力トークン　{planner.output:,}")
    st.caption(f"1回の入力目安　{planner.budget:,} トークン")
    st.caption("推定入力の20％と2,048トークンの余裕を確保しています．")
    st.caption("推定方法　" + ("tiktoken（o200k_base）" if planner.enc else "文字種別の概算"))
    doc_details = st.container()

if not source.confirmed:
    st.stop()
filename = source.file_name or ""
if Path(filename).suffix.lower() != ".docx" or not source.data_bytes:
    st.warning("Wordファイル（.docx）を読み込んでください．")
    st.stop()

# 文書の内容と読み取り条件で識別する。同名・同容量の差し替えにも対応。
doc_key = (sub, filename, hashlib.sha256(source.data_bytes).digest(), style, chapter, merge)
session_key = f"{PAGE_NAME}__document"
doc = st.session_state.get(session_key)
if not doc or doc["key"] != doc_key:
    try:
        with st.spinner("Wordの本文・見出し・表を読み取っています…"):
            text, stats = build_intermediate_text(
                Document(BytesIO(source.data_bytes)), base_chapter=int(chapter),
                mode={"簡素":"simple", "標準":"standard", "詳細":"detailed"}[style],
                use_same_left_placeholder=merge != "そのまま",
            )
    except Exception as exc:
        st.error(f"Wordファイルを読み込めませんでした．{exc}")
        st.stop()
    if not text.strip():
        st.warning("校正できる文字がありません．文書の内容をご確認ください．")
        st.stop()
    doc = dict(key=doc_key, original=Part(text.strip()), stats=stats)
    st.session_state[session_key] = doc

original = doc["original"]
numbered = original.numbered()
st.caption(f"{filename}　読み取った表 {doc['stats']['table']:,}件")
st.text_area("行番号付きプレビュー", value=numbered, height=260, disabled=True)
st.subheader("② Word校正")
plan_key = (model_key, mode, system, planner.output, planner.budget, bool(planner.enc))
work = doc.get("work")
if not work or work["key"] != plan_key:
    with st.spinner("校正する範囲を確認しています…"):
        size = planner.size(original)
        try:
            parts = word_parts(planner, original, size)
        except ValueError as exc:
            st.error(str(exc))
            st.stop()
        work = dict(key=plan_key, size=size, parts=parts, job=None, reports={})
        doc["work"] = work

parts, job = work["parts"], work["job"]
with doc_details:
    st.caption(f"本文の推定トークン数（行番号込み）　{work['size']:,}")
    st.caption(f"1回の本文枠　{planner.capacity:,}")
    st.caption(f"本文枠に対する全文の割合　{work['size']/planner.capacity:.1%}")
    st.caption(f"当初の校正予定　{len(parts)}回")

resume = job is not None and bool(job.pending)
notice = st.empty()
if resume:
    notice.warning(f"校正は未完了です．完了した部分を保持しています．残り{len(job.pending)}部分です．")
elif len(parts) == 1:
    notice.caption("全文を一度に校正します．")
else:
    notice.caption(f"長い文書のため，{len(parts)}回に分けて校正し，結果を一つにまとめます．")

if st.button("校正を再開" if resume else "Word校正", type="primary", key=f"{PAGE_NAME}__run"):
    if not resume:
        job = Job(parts.copy())
        work.update(job=job, reports={})
    bar = st.progress(0.0)
    status = st.empty()

    def progress(done, count, part):
        bar.progress(done/count)
        status.write(f"校正中（{done+1} / {count}）　{part.first}～{part.last}行"
                     + ("　容量に合わせて再分割しました．" if part.depth else ""))

    try:
        job.run(planner, busy_args=dict(projects_root=PROJECTS_ROOT, user_sub=str(sub),
                app_name=APP_DIR.name, page_name=PAGE_NAME),
                meta=dict(feature="word_proofreading_policy", action="analyze_policy",
                          input_method=source.source_type, input_chars=len(original.text),
                          lines=original.last, mode=mode, source_filename=filename,
                          dl_format=fmt), progress=progress)
    except Exception as exc:
        part = job.pending[0]
        status.error(f"{part.first}～{part.last}行の校正が未完了です．{exc}")
        st.info("同じ入力と設定でボタンをもう一度押すと，未完了の部分から再開します．")
        show_usage(job, model_key)
        st.stop()
    notice.empty()
    bar.progress(1.0)
    status.success(f"校正が完了しました．指摘は{len(job.rows):,}件です．")

if job is None:
    st.stop()
if not job.pending:
    st.subheader("📋 校正方針")
    if job.rows:
        inject_proof_table_css()
        st.markdown(md_table_to_html(escape(job.table(), quote=False)), unsafe_allow_html=True)
    else:
        st.info("今回の校正で指摘はありませんでした．")
show_usage(job, model_key)
if not job.pending:
    if job.rows:
        render_highlights(original.text, job.rows)
    download(work, job, fmt, filename, numbered, model_key, mode, extra)
