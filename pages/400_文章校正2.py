# -*- coding: utf-8 -*-
# text_studio_app/pages/400_文章校正2.py
# ============================================================
# 📝 文章校正（解析：校正方針の抽出）
#
# ✅ 新テンプレ準拠（正本）：
# - page_session_heartbeat でログイン/heartbeat
# - busy_run で ai_runs.db を必ず記録
# - AI呼び出しは common_lib.ai.routing_with_status（providers 直叩き禁止）
# - tokens/cost は「返ってきた範囲」で busy/UI に反映（推計しない）
# - 後処理（tokens/cost/busy反映）は common_lib.busy.apply_text_result に寄せる
# - 分割・再試行を含む各呼出しの実績を合算
#
# UI方針：
# - use_container_width は使わない
# - st.form は使わない
# - st.button()/st.download_button() に width 引数は使わない
# ============================================================

from __future__ import annotations

# ============================================================
# imports（stdlib）
# ============================================================
from functools import lru_cache
from pathlib import Path
import sys
import re
import hashlib
from html import escape
from typing import Any
from io import BytesIO

# ============================================================
# imports（3rd party）
# ============================================================
import streamlit as st

# ============================================================
# ページ設定
# - st.set_page_config は最初に1回だけ実行する
# ============================================================
st.set_page_config(
    page_title="Text Studio / 文章校正 v2",
    page_icon="📝",
    layout="wide",
)

# ============================================================
# パス設定
# - common_lib / app lib を import できるようにする
# ============================================================
_THIS = Path(__file__).resolve()
APP_DIR = _THIS.parents[1]
PROJ_DIR = _THIS.parents[2]
MONO_ROOT = _THIS.parents[3]

for p in (MONO_ROOT, PROJ_DIR, APP_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

PROJECTS_ROOT = MONO_ROOT
APP_NAME = APP_DIR.name
PAGE_NAME = _THIS.stem

# ============================================================
# common_lib（ページ共通UI）
# - header / banner / theme / login
# ============================================================
from common_lib.ui.page_header import render_standard_page_header

# ============================================================
# common_lib（AI実行管理）
# - busy_run / 実行サマリ / usage反映
# ============================================================
from lib.proofreading.capacity_proof import Job, Part, Planner
from common_lib.ai.models import TEXT_MODEL_CATALOG, DEFAULT_TEXT_MODEL_KEY
from common_lib.ui.model_picker import render_text_model_picker

# ============================================================
# common_lib（費用・為替）
# - ページ側で為替入力はさせない
# ============================================================
from common_lib.ai.costs.fx import get_default_usd_jpy

# ============================================================
# common_lib（File Input）
# ============================================================
from common_lib.ui.input_source import render_input_source

# ============================================================
# common_lib（Inbox保存）
# ============================================================
from common_lib.inbox.inbox_ops.ingest import ingest_to_inbox
from common_lib.inbox.inbox_common.types import (
    IngestRequest,
    InboxNotAvailable,
    QuotaExceeded,
    IngestFailed,
)


# ============================================================
# lib（テキスト読み込み）
# ============================================================
from lib.text_loaders import (
    extract_pdf_text,
    load_text_from_paste,
    load_text_generic,
)

# ============================================================
# lib（校正プロンプト）
# ============================================================
from lib.proofreading.prompts import (
    MODE_DEFS,
    build_system_prompt,
)

# ============================================================
# lib（校正説明UI）
# ============================================================
from lib.explanations.exp_proofreading2 import (
    render_proofreading2_page_intro,
    render_proofreading2_help_expander,
)

# ============================================================
# lib（校正UIユーティリティ）
# ============================================================
from lib.proofreading.ui_utils import (
    display_pdf_bytes,
    inject_proof_table_css,
    md_table_to_html,
)

# ============================================================
# lib（校正レポート出力）
# ============================================================
from lib.proofreading.report_builders import (
    build_policy_docx_bytes as build_policy_docx_bytes_core,
    build_policy_pdf_bytes as build_policy_pdf_bytes_core,
)

# ============================================================
# 共通ヘッダー
# - settings.toml から BANNER_KEY を取得
# - banner / theme / intro CSS を描画
# - page_session_heartbeat を実行
# - title / subtitle / ログイン状態を描画
# ============================================================
sub, theme, BANNER_KEY, settings = render_standard_page_header(
    st_module=st,
    projects_root=PROJECTS_ROOT,
    app_dir=APP_DIR,
    app_name=APP_NAME,
    page_name=PAGE_NAME,
    title="📝 文章校正 v2",
    subtitle_text="AIによる文章校正と原文のハイライト",
    default_banner_key="navy_dark",
)

# ============================================================
# ページ説明
# ============================================================
render_proofreading2_page_intro()

# ============================================================
# ヘルプ
# ============================================================
render_proofreading2_help_expander(
    theme=theme,
)


# 🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪
# ============================================================
# ＜＜＜＜＜＜　前処理
# ============================================================
# 🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪


# 🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩
# ============================================================
# 定数　／　session_state
# ============================================================
# 🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩

# ============================================================
# 定数（モデル / モード / Inbox）
# ============================================================
DEFAULT_MODEL_KEY = DEFAULT_TEXT_MODEL_KEY
DEFAULT_MODE = "通常校正"
PROOF_MODES = ("厳格校正", "通常校正", "簡易校正")
INBOX_PAGE_SIZE = 8

# ============================================================
# セッションキー（入力共通）
# ============================================================
K_SRC_TEXT = f"{PAGE_NAME}__proof_src_text"
K_SRC_NAME = f"{PAGE_NAME}__proof_src_name"

st.session_state.setdefault(K_SRC_TEXT, "")
st.session_state.setdefault(K_SRC_NAME, "")

# ============================================================
# セッションキー（usage/cost：推計しない）
# ============================================================
K_LAST_IN_TOK = f"{PAGE_NAME}__last_in_tok"
K_LAST_OUT_TOK = f"{PAGE_NAME}__last_out_tok"
st.session_state.setdefault(K_LAST_IN_TOK, None)
st.session_state.setdefault(K_LAST_OUT_TOK, None)
# ============================================================
# セッションキー（生成済みレポート保持）
# ============================================================
K_LAST_PDF_BYTES = f"{PAGE_NAME}__last_pdf_bytes"
K_LAST_DOCX_BYTES = f"{PAGE_NAME}__last_docx_bytes"
K_LAST_PDF_NAME = f"{PAGE_NAME}__last_pdf_name"
K_LAST_DOCX_NAME = f"{PAGE_NAME}__last_docx_name"
K_LAST_REPORT_ORIGIN = f"{PAGE_NAME}__last_report_origin"

st.session_state.setdefault(K_LAST_PDF_BYTES, None)
st.session_state.setdefault(K_LAST_DOCX_BYTES, None)
st.session_state.setdefault(K_LAST_PDF_NAME, "")
st.session_state.setdefault(K_LAST_DOCX_NAME, "")
st.session_state.setdefault(K_LAST_REPORT_ORIGIN, {})

# ============================================================
# セッションキー（校正結果保持）
# ============================================================
K_LAST_PLAN_MD = f"{PAGE_NAME}__last_plan_md"
K_LAST_NUMBERED_PREVIEW = f"{PAGE_NAME}__last_numbered_preview"
K_LAST_USED_FILE_NAME = f"{PAGE_NAME}__last_used_file_name"
K_LAST_MODE = f"{PAGE_NAME}__last_mode"
K_LAST_CHOSEN_MODEL = f"{PAGE_NAME}__last_chosen_model"

st.session_state.setdefault(K_LAST_PLAN_MD, "")
st.session_state.setdefault(K_LAST_NUMBERED_PREVIEW, "")
st.session_state.setdefault(K_LAST_USED_FILE_NAME, "")
st.session_state.setdefault(K_LAST_MODE, "")
st.session_state.setdefault(K_LAST_CHOSEN_MODEL, "")

# ============================================================
# セッションキー（テンプレ準拠：model_key）
# ============================================================
K_MODEL_KEY = f"{PAGE_NAME}__model_key"
st.session_state.setdefault(K_MODEL_KEY, DEFAULT_MODEL_KEY)

# ============================================================
# セッションキー（サイドバー）
# ============================================================
if st.session_state.get(f"{PAGE_NAME}__proof_mode") not in PROOF_MODES:
    st.session_state[f"{PAGE_NAME}__proof_mode"] = DEFAULT_MODE
st.session_state.setdefault(f"{PAGE_NAME}__extra_user_prompt", "")


# helper：Gemini availability（テンプレ準拠）
# - sidebar 再描画ごとの import を避けるためキャッシュ
# ============================================================
@lru_cache(maxsize=1)
def _gemini_available() -> bool:
    try:
        from google import genai  # google-genai
        _ = genai
        return True
    except Exception:
        return False

# ============================================================
# ============================================================
# 追加プロンプト入力
# ============================================================
def _clean_policy_original_text(value: str) -> str:
    # ------------------------------------------------------------
    # 「原文」セルを元テキストとの照合用に整える
    # - Markdownの強調記号・code記号だけ除去
    # - <br> は改行へ変換
    # - 外側の引用符は1組だけ除去
    # ------------------------------------------------------------
    text = str(value or "").strip()

    text = re.sub(
        r"<br\s*/?>",
        "\n",
        text,
        flags=re.IGNORECASE,
    )
    text = text.replace("**", "")
    text = text.replace("__", "")
    text = text.replace("`", "")
    text = text.strip()

    quote_pairs = (
        ("「", "」"),
        ("『", "』"),
        ('"', '"'),
        ("“", "”"),
        ("'", "'"),
    )

    for left, right in quote_pairs:
        if (
            len(text) >= 2
            and text.startswith(left)
            and text.endswith(right)
        ):
            text = text[len(left):len(text) - len(right)].strip()
            break

    return text


def render_highlights(text, rows):
    """校正済みの行番号と原文列を使い、該当行内だけを照合する。"""
    lines = text.split("\n")
    by_line = {}
    unmatched = 0
    for number, row in rows:
        original = row.split("|")[3].strip()
        line = lines[number - 1]
        if original not in line:
            original = _clean_policy_original_text(original)
        if original and original in line:
            by_line.setdefault(number, set()).add(original)
        else:
            unmatched += 1

    rendered_lines = []
    for number, line in enumerate(lines, 1):
        targets = by_line.get(number)
        if targets:
            # 同じ位置から始まる候補は長い語を優先し、タグ内の原文もエスケープする。
            pattern = "|".join(re.escape(word) for word in sorted(targets, key=len, reverse=True))
            fragments, cursor = [], 0
            for match in re.finditer(pattern, line):
                fragments.append(escape(line[cursor:match.start()]))
                fragments.append('<span class="proof-original-highlight">' + escape(match.group()) + '</span>')
                cursor = match.end()
            fragments.append(escape(line[cursor:]))
            body = "".join(fragments)
        else:
            body = escape(line)
        rendered_lines.append(
            '<div class="proof-preview-line">'
            f'<span class="proof-preview-number">[{number:04d}]</span>'
            f'<span class="proof-preview-text">{body}</span></div>'
        )
    if unmatched:
        st.caption(f"原文と一致しない指摘が{unmatched}件あります．校正方針の表でご確認ください．")

    st.markdown(
        """
        <style>
        .proof-highlight-preview {
            border: 1px solid rgba(128, 128, 128, 0.28);
            border-radius: 8px;
            padding: 10px 12px;
            max-height: 520px;
            overflow-y: auto;
            background: rgba(128, 128, 128, 0.035);
        }

        .proof-preview-line {
            display: flex;
            align-items: flex-start;
            gap: 0.7rem;
            min-height: 1.45rem;
            font-family:
                ui-monospace,
                SFMono-Regular,
                Menlo,
                Monaco,
                Consolas,
                "Liberation Mono",
                "Courier New",
                monospace;
            font-size: 0.92rem;
            line-height: 1.5;
        }

        .proof-preview-number {
            flex: 0 0 4.8rem;
            color: #6b7280;
            user-select: none;
        }

        .proof-preview-text {
            flex: 1 1 auto;
            white-space: pre-wrap;
            overflow-wrap: anywhere;
        }

        .proof-original-highlight {
            background: #fff59d;
            color: inherit;
            border-radius: 3px;
            padding: 0 2px;
            box-shadow: inset 0 -1px 0 rgba(180, 140, 0, 0.35);
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    st.markdown(
        '<div class="proof-highlight-preview">'
        + "".join(rendered_lines)
        + "</div>",
        unsafe_allow_html=True,
    )


def render_policy_preview() -> str:

    return (
        st.text_area(
            "追加プロンプト（任意）",
            key=f"{PAGE_NAME}__extra_user_prompt",
            placeholder="例）外来語はカタカナ優先。製品名や固有名詞は原文どおりに保持。",
            height=100,
        )
        or ""
    )

# 🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩
# ============================================================
# サイドバー
# ============================================================
# 🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩

# ============================================================
# Sidebar（設定）
# ============================================================
with st.sidebar:
    #st.header("設定")

    # ------------------------------------------------------------
    # モデル選択（テンプレ準拠）
    # - Gemini の有効/無効をページ側で厳密判定しない（表示は常に可能）
    # - 実行時エラーは common_lib 側で扱う
    # ------------------------------------------------------------
    model_key = render_text_model_picker(
        title="🧠 使用モデル選択",
        catalog=TEXT_MODEL_CATALOG,
        session_key=K_MODEL_KEY,
        default_key=DEFAULT_MODEL_KEY,
        page_name=PAGE_NAME,
        gemini_available=_gemini_available(),
    )

    # ------------------------------------------------------------
    # 解析モード
    # ------------------------------------------------------------
    st.caption("通常の文章には「通常校正」をお使いください．")
    st.radio(
        "🛠 解析モード",
        options=PROOF_MODES,
        key=f"{PAGE_NAME}__proof_mode",
        help="\n\n".join([f"・{k}: {MODE_DEFS[k]['desc']}" for k in PROOF_MODES]),
    )



# 🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪
# ============================================================
# ＜＜＜＜＜＜　メイン処理
# ============================================================
# 🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪🟪

# ============================================================
# extra prompt（expander内のテキストエリア）
# ============================================================
st.divider()
#st.markdown("##### プロンプトの追加設定（任意）")
extra_prompt = render_policy_preview()
mode = st.session_state[f"{PAGE_NAME}__proof_mode"]
try:
    planner = Planner(model_key, build_system_prompt(mode=mode, extra=extra_prompt))
except ValueError as exc:
    st.warning(str(exc))
    st.stop()
with st.sidebar.expander("詳細情報（モデルと送信容量）", expanded=False):
    st.caption("モデルの上限（単位：トークン）")
    if planner.limits.context_tokens:
        st.caption(f"入出力合計上限　{planner.limits.context_tokens:,}")
    if planner.limits.input_tokens:
        st.caption(f"入力上限　{planner.limits.input_tokens:,}")
    st.caption(f"最大出力トークン　{planner.output:,}")
    st.divider()
    st.caption(f"1回の入力目安　{planner.budget:,}")
    st.caption("推定入力の20％と2,048トークンの余裕を確保しています．")
    st.caption("推定方法　" + ("tiktoken（o200k_base）" if planner.enc else "文字種別の概算"))
    details = st.container()

st.divider()
st.subheader("① 校正文章の設定")

# ============================================================
# 入力ソース選択（正本UI）
# - paste / upload / inbox のUIだけ common_lib に寄せる
# - ファイル内容の解釈・抽出はこのページ側で行う
# ============================================================
input_result = render_input_source(
    projects_root=PROJECTS_ROOT,
    user_sub=sub,
    page_name=PAGE_NAME,
    key_prefix=f"{PAGE_NAME}__proof_input",
    allowed_sources=["paste", "upload", "inbox"],
    upload_types=["docx", "txt", "pdf"],
    inbox_kinds=None,
    inbox_extensions=["docx", "txt", "pdf"],
    input_label="入力方法",
    paste_label="ここに本文を貼り付け",
    upload_label=".txt / .pdf / .docx をアップロード",
    #confirm_button_label="① 解析",
    inbox_page_size=INBOX_PAGE_SIZE,
)

if not input_result.confirmed:
    st.info("まず校正テキストを設定してください。")
    st.stop()

# ============================================================
# 解析ボタン
# ============================================================

st.divider()
st.subheader("② 文章校正")
current_mode = st.session_state.get(f"{PAGE_NAME}__proof_mode", DEFAULT_MODE)
st.markdown(
    f"""
    <div style="
        padding:6px 10px;
        border-radius:6px;
        background-color:#ffe9c6;
        color:#8a4b0f;
        font-weight:bold;
        font-size:0.95rem;
        border:1px solid #f0b76a;
        white-space:nowrap;
        display:inline-block;
    ">
        🧭 解析モード：{current_mode}
    </div>
    """,
    unsafe_allow_html=True,
)
st.markdown(
        "<div style='height:16px'></div>",
        unsafe_allow_html=True,
    )


# ============================================================
# 入力確定時：ページ側でテキスト化する
# - common_lib はファイルをそのまま返すだけ
# ============================================================
K_LAST_ACCEPTED_INPUT_SIG = f"{PAGE_NAME}__last_accepted_input_sig"

st.session_state.setdefault(
    K_LAST_ACCEPTED_INPUT_SIG,
    "",
)

payload = (input_result.text or "").encode("utf-8") if input_result.source_type == "paste" else input_result.data_bytes or b""
input_sig = (sub, input_result.source_type, input_result.file_name, hashlib.sha256(payload).hexdigest())

if (
    input_result.confirmed
    and st.session_state[K_LAST_ACCEPTED_INPUT_SIG] != input_sig
):

    # ------------------------------------------------------------
    # 入力変更時は前回結果を破棄
    # ------------------------------------------------------------
    st.session_state[K_LAST_PLAN_MD] = ""
    st.session_state[K_LAST_NUMBERED_PREVIEW] = ""
    st.session_state[K_LAST_USED_FILE_NAME] = ""
    st.session_state[K_LAST_MODE] = ""
    st.session_state[K_LAST_CHOSEN_MODEL] = ""

    st.session_state[K_LAST_PDF_BYTES] = None
    st.session_state[K_LAST_DOCX_BYTES] = None
    st.session_state[K_LAST_PDF_NAME] = ""
    st.session_state[K_LAST_DOCX_NAME] = ""
    st.session_state[K_LAST_REPORT_ORIGIN] = {}

    src_text_new = ""
    used_file_name_new = input_result.file_name or "input.txt"

    # ------------------------------------------------------------
    # paste
    # ------------------------------------------------------------
    if input_result.source_type == "paste":
        src_text_new = load_text_from_paste(
            input_result.text,
            normalize=True,
            collapse_blanks=False,
            keep_blank_lines=1,
            trim_trailing=True,
        )
        used_file_name_new = "pasted_text.txt"

    # ------------------------------------------------------------
    # upload / inbox
    # ------------------------------------------------------------
    else:
        data_bytes = input_result.data_bytes or b""
        if not data_bytes:
            st.warning("ファイルの読み込みに失敗しました（0バイト）。")
            st.stop()

        fn = input_result.file_name or "input_file"
        lower = fn.lower()

        if lower.endswith(".pdf"):
            st.subheader("📄 PDFプレビュー")
            display_pdf_bytes(
                data_bytes,
                height=600,
            )

            try:
                stats = extract_pdf_text(data_bytes)
            except RuntimeError as e:
                st.error(str(e))
                st.stop()

            if int(stats.get("visible", 0)) < 20:
                st.warning(
                    "このPDFは画像PDF（テキスト層なし）と判定しました。"
                    "OCRツールでテキスト化してから再度お試しください。"
                )
                st.stop()

            src_text_new = str(stats.get("text") or "").strip()

        else:
            pseudo = BytesIO(data_bytes)
            pseudo.name = fn

            try:
                src_text_new = load_text_generic(pseudo)
            except RuntimeError as e:
                st.error(str(e))
                st.stop()

            src_text_new = str(src_text_new or "").strip()

        used_file_name_new = fn

    # ------------------------------------------------------------
    # 入力チェック
    # ------------------------------------------------------------
    if not str(src_text_new or "").strip():
        st.warning("テキストを取得できませんでした。別の入力でお試しください。")
        st.stop()

    # ------------------------------------------------------------
    # 解析用正本へ確定
    # - テキスト化に成功した後だけ処理済み signature を記録する
    # ------------------------------------------------------------
    st.session_state[K_SRC_TEXT] = str(src_text_new or "").strip()
    st.session_state[K_SRC_NAME] = used_file_name_new
    st.session_state[K_LAST_ACCEPTED_INPUT_SIG] = input_sig

# ============================================================
# 解析の実行
# ============================================================
confirmed_text = str(st.session_state.get(K_SRC_TEXT) or "").strip()

used_file_name = st.session_state[K_SRC_NAME]
if used_file_name.lower().endswith(".docx"):
    st.info("Wordから本文と表内の文字を取り出します．表の位置や構造を考慮する場合は「Word校正」をお使いください．")
elif used_file_name.lower().endswith(".pdf"):
    st.info("PDFから読み取れたテキストを校正します．画像内の文字は対象外です．")

original = Part(confirmed_text.replace("\r\n", "\n").replace("\r", "\n"))
numbered_preview = original.numbered()
st.markdown("##### 行番号付きプレビュー")
st.text_area("原文（番号付きプレビュー）", value=numbered_preview, height=260,
             label_visibility="collapsed", disabled=True)

# 同じ入力・モデル・指示での再描画や再開に限り、計算済みの計画を使う。
key = (input_sig, model_key, mode, planner.system, planner.budget, planner.output, bool(planner.enc))
work_key = f"{PAGE_NAME}__proof_work"
work = st.session_state.get(work_key)
if not work or work["key"] != key:
    size = planner.size(original)
    try:
        parts = planner.plan(original, size)
    except ValueError as exc:
        st.error(str(exc))
        st.stop()
    work = dict(key=key, parts=parts, size=size, job=None)
    st.session_state[work_key] = work
    st.session_state[K_LAST_PLAN_MD] = ""

parts = work["parts"]
job = work["job"]
with details:
    st.caption(f"本文の推定トークン数（行番号込み）　{work['size']:,}")
    st.caption(f"1回の本文枠　{planner.capacity:,}")
    st.caption(f"本文枠に対する全文の割合　{work['size']/planner.capacity:.1%}")
    st.caption(f"当初の校正予定　{len(parts)}回")

resume = job is not None and bool(job.pending)
notice = st.empty()
if resume:
    notice.warning(f"校正は未完了です．完了した{job.done}部分を保持しています．残り{len(job.pending)}部分を再開できます．")
else:
    notice.caption("全文を一度に校正します．" if len(parts) == 1 else
               f"長い文章のため，{len(parts)}回に分けて校正し，結果を一つにまとめます．")
want_analyze = st.button("校正を再開" if resume else "文章校正", type="primary", key=f"{PAGE_NAME}__run_proof")


def format_total(job, field, fmt, unit=""):
    value = job.total(field)
    if value is not None:
        return format(value, fmt) + unit
    known = [r[field] for r in job.records if r.get(field) is not None]
    return format(sum(known), fmt) + unit + "（取得分のみ）" if known else "未取得"


def show_usage(job):
    st.caption(f"AI呼び出し {len(job.records)}回（再試行を含む）　"
               f"費用 {format_total(job, 'jpy', ',.2f', '円')} ／ {format_total(job, 'usd', '.6f', 'ドル')}　"
               f"処理時間 {format_total(job, 'seconds', '.1f', '秒')}")
    with st.expander("利用実績の詳細", expanded=False):
        st.caption(f"{model_key}　入力 {format_total(job, 'input', ',d')} ／ 出力 {format_total(job, 'output', ',d')} トークン")
        for i, row in enumerate(job.records, 1):
            st.caption(f"{i}回目　入力 {row.get('input') if row.get('input') is not None else '—'} ／ "
                       f"出力 {row.get('output') if row.get('output') is not None else '—'}　"
                       f"費用 {row.get('jpy') if row.get('jpy') is not None else '—'} 円")


if want_analyze:
    if not resume:
        job = Job(parts.copy())
        work["job"] = job
    st.session_state[K_LAST_PLAN_MD] = ""
    st.session_state[K_LAST_PDF_BYTES] = None
    st.session_state[K_LAST_DOCX_BYTES] = None
    st.session_state[K_LAST_REPORT_ORIGIN] = {}
    bar = st.progress(0.0)
    status = st.empty()

    def progress(done, total, part):
        bar.progress(done / total)
        status.write(f"校正中（{done+1} / {total}）　{part.first}～{part.last}行"
                     + ("　容量に合わせて再分割しました．" if part.depth else ""))

    try:
        job.run(planner, busy_args=dict(projects_root=PROJECTS_ROOT, user_sub=str(sub),
                app_name=APP_NAME, page_name=PAGE_NAME),
                meta=dict(feature="proofreading_policy", action="analyze_policy",
                          input_method=input_result.source_type, input_chars=len(original.text),
                          lines=original.last, mode=mode), progress=progress)
    except Exception as exc:
        part = job.pending[0]
        status.error(f"{part.first}～{part.last}行の校正が未完了です．{exc}")
        st.info("同じ入力と設定でボタンをもう一度押すと，未完了の部分から再開します．")
        show_usage(job)
        st.stop()

    notice.empty()
    bar.progress(1.0)
    status.success(f"校正が完了しました．指摘は{len(job.rows):,}件です．")
    st.session_state[K_LAST_PLAN_MD] = job.table()
    st.session_state[K_LAST_NUMBERED_PREVIEW] = numbered_preview
    st.session_state[K_LAST_USED_FILE_NAME] = used_file_name
    st.session_state[K_LAST_MODE] = mode
    st.session_state[K_LAST_CHOSEN_MODEL] = model_key
    st.session_state[K_LAST_IN_TOK] = job.total("input")
    st.session_state[K_LAST_OUT_TOK] = job.total("output")

if job is None:
    st.stop()
if job.pending:
    show_usage(job)
    st.stop()
st.subheader("📋 校正方針")
if job.rows:
    inject_proof_table_css()
    st.markdown(md_table_to_html(escape(st.session_state[K_LAST_PLAN_MD], quote=False)), unsafe_allow_html=True)
else:
    st.info("今回の校正で指摘はありませんでした．")
show_usage(job)
if job.rows:
    st.divider()
    st.markdown("### 校正箇所の確認")
    st.caption("校正方針の「原文」と同じ文字列を，該当する行で黄色く表示します．")
    render_highlights(original.text, job.rows)

# ============================================================
# ダウンロード / Inbox保存
# - session_state を正本にする
# - download_button / Inbox保存後のrerunでも残る
# ============================================================
if st.session_state.get(K_LAST_PLAN_MD):

    st.divider()
    st.markdown("### ③ 校正方針をダウンロード")

    file_base = (
        str(st.session_state.get(K_LAST_USED_FILE_NAME) or "pasted_text")
    ).rsplit(".", 1)[0]

    mode_label = str(
        st.session_state.get(K_LAST_MODE) or ""
    ).replace(" ", "")

    file_stub = (
        f"校正結果_{file_base}_[{mode_label}]"
        if mode_label
        else f"校正結果_{file_base}"
    )

    in_t = st.session_state.get(K_LAST_IN_TOK)
    out_t = st.session_state.get(K_LAST_OUT_TOK)

    if isinstance(in_t, int) and isinstance(out_t, int):
        usage_summary = {
            "input_tokens": int(in_t),
            "output_tokens": int(out_t),
            "total_tokens": int(in_t + out_t),
        }
    else:
        usage_summary = {}

    fx = get_default_usd_jpy()
    usd_jpy = float(fx.usd_jpy)

    def _format_cost_lines(*args: Any, **kwargs: Any) -> list[str]:
        return ["AI利用料金　" + format_total(job, "jpy", ",.2f", "円")]

    if not st.session_state.get(K_LAST_PDF_BYTES):
        try:
            pdf_bytes = build_policy_pdf_bytes_core(
                original_numbered_preview=escape(str(st.session_state.get(K_LAST_NUMBERED_PREVIEW) or ""), quote=False),
                plan_md=escape(str(st.session_state.get(K_LAST_PLAN_MD) or ""), quote=False),
                model=str(st.session_state.get(K_LAST_CHOSEN_MODEL) or ""),
                mode=str(st.session_state.get(K_LAST_MODE) or ""),
                extra_prompt=escape(str(st.session_state.get(f"{PAGE_NAME}__extra_user_prompt") or ""), quote=False),
                src_name=escape(str(st.session_state.get(K_LAST_USED_FILE_NAME) or "pasted_text.txt"), quote=False),
                usage_summary=usage_summary,
                usd_jpy=usd_jpy,
                format_cost_lines=_format_cost_lines,
            )

            st.session_state[K_LAST_PDF_BYTES] = pdf_bytes
            st.session_state[K_LAST_PDF_NAME] = f"{file_stub}.pdf"
        except Exception as exc:
            st.warning(f"PDFを生成できませんでした．Word形式をご利用ください．{exc}")

    if not st.session_state.get(K_LAST_DOCX_BYTES):
        data_docx, ext = build_policy_docx_bytes_core(
            original_numbered_preview=str(st.session_state.get(K_LAST_NUMBERED_PREVIEW) or ""),
            plan_md=str(st.session_state.get(K_LAST_PLAN_MD) or ""),
            model=str(st.session_state.get(K_LAST_CHOSEN_MODEL) or ""),
            mode=str(st.session_state.get(K_LAST_MODE) or ""),
            extra_prompt=str(st.session_state.get(f"{PAGE_NAME}__extra_user_prompt") or ""),
            src_name=str(st.session_state.get(K_LAST_USED_FILE_NAME) or "pasted_text.txt"),
            usage_summary=usage_summary,
            usd_jpy=usd_jpy,
            format_cost_lines=_format_cost_lines,
        )

        st.session_state[K_LAST_DOCX_BYTES] = data_docx
        st.session_state[K_LAST_DOCX_NAME] = f"{file_stub}{ext}"

    if not st.session_state.get(K_LAST_REPORT_ORIGIN):
        st.session_state[K_LAST_REPORT_ORIGIN] = {
            "app": APP_NAME,
            "page": PAGE_NAME,
            "source_filename": str(st.session_state.get(K_LAST_USED_FILE_NAME) or ""),
            "mode": str(st.session_state.get(K_LAST_MODE) or ""),
            "model": str(st.session_state.get(K_LAST_CHOSEN_MODEL) or ""),
        }

    col_pdf_dl, col_word_dl, col_pdf_inbox, col_word_inbox = st.columns(4)

    with col_pdf_dl:
        if st.session_state.get(K_LAST_PDF_BYTES):
            st.download_button(
                "PDFとして保存",
                data=st.session_state[K_LAST_PDF_BYTES],
                file_name=st.session_state[K_LAST_PDF_NAME],
                mime="application/pdf",
                key=f"{PAGE_NAME}__dl_pdf",
                on_click="ignore",
            )
        else:
            st.warning("PDFを生成できませんでした。")

    with col_word_dl:
        if st.session_state.get(K_LAST_DOCX_BYTES):
            st.download_button(
                "Wordとして保存",
                data=st.session_state[K_LAST_DOCX_BYTES],
                file_name=st.session_state[K_LAST_DOCX_NAME],
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key=f"{PAGE_NAME}__dl_word",
                on_click="ignore",
            )
        else:
            st.warning("Wordを生成できませんでした。")

    with col_pdf_inbox:
        if st.button(
            "PDFをInboxへ保存",
            type="secondary",
            key=f"{PAGE_NAME}__save_pdf_to_inbox",
        ):
            try:
                pdf_data = st.session_state.get(K_LAST_PDF_BYTES)
                pdf_filename = st.session_state.get(K_LAST_PDF_NAME)
                origin_base = dict(st.session_state.get(K_LAST_REPORT_ORIGIN) or {})

                if not pdf_data or not pdf_filename:
                    st.error("❌ PDFが生成されていないため保存できません。")
                    st.stop()

                origin = dict(origin_base)
                origin["action"] = "proofreading_report_pdf"

                ingest_to_inbox(
                    projects_root=PROJECTS_ROOT,
                    req=IngestRequest(
                        user_sub=sub,
                        filename=pdf_filename,
                        data=pdf_data,
                        tags_json='["text_studio/proofreading_report/pdf"]',
                        origin=origin,
                    ),
                )

                st.success("PDFをInboxに保存しました。")

            except InboxNotAvailable:
                st.error("❌ Inbox が存在しません。ストレージ接続を確認してください。")

            except QuotaExceeded as e:
                st.error(
                    f"❌ 容量オーバーです。"
                    f" 現在={e.current} / 追加={e.incoming} / 上限={e.quota}"
                )

            except IngestFailed as e:
                st.error(f"❌ Inbox への保存に失敗しました: {e}")

    with col_word_inbox:
        if st.button(
            "WordをInboxへ保存",
            type="secondary",
            key=f"{PAGE_NAME}__save_word_to_inbox",
        ):
            try:
                docx_data = st.session_state.get(K_LAST_DOCX_BYTES)
                docx_filename = st.session_state.get(K_LAST_DOCX_NAME)
                origin_base = dict(st.session_state.get(K_LAST_REPORT_ORIGIN) or {})

                if not docx_data or not docx_filename:
                    st.error("❌ Wordが生成されていないため保存できません。")
                    st.stop()

                origin = dict(origin_base)
                origin["action"] = "proofreading_report_word"

                ingest_to_inbox(
                    projects_root=PROJECTS_ROOT,
                    req=IngestRequest(
                        user_sub=sub,
                        filename=docx_filename,
                        data=docx_data,
                        tags_json='["text_studio/proofreading_report/word"]',
                        origin=origin,
                    ),
                )

                st.success("WordをInboxに保存しました。")

            except InboxNotAvailable:
                st.error("❌ Inbox が存在しません。ストレージ接続を確認してください。")

            except QuotaExceeded as e:
                st.error(
                    f"❌ 容量オーバーです。"
                    f" 現在={e.current} / 追加={e.incoming} / 上限={e.quota}"
                )

            except IngestFailed as e:
                st.error(f"❌ Inbox への保存に失敗しました: {e}")
