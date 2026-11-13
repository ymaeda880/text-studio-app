# -*- coding: utf-8 -*-
# /Users/macmini2025/projects/text_studio_project/
# text_studio_app/lib/ai_chat2/page_ui.py
# ============================================================
# AIチャットの画面構成．各工程の関数を順番に呼び出す．
# ============================================================
import streamlit as st
from common_lib.ui.page_header import render_standard_page_header
from lib.ai_chat2.explanation import (
    render_ai_chat_page_intro,
    render_ai_chat_help_expander,
)
from lib.ai_chat2.state import initialize_state
from lib.ai_chat2.ui import (
    render_job_selection, render_settings, render_document_context,
    render_conversation, render_downloads, render_usage,
)


# ============================================================
# 認証と各画面の呼び出しをまとめる
# ============================================================
def render_ai_chat_page(*, projects_root, app_dir, page_name):
    sub, theme, banner, settings = render_standard_page_header(
        st_module=st, projects_root=projects_root, app_dir=app_dir,
        app_name=app_dir.name, page_name=page_name, title='💬 AIチャット2',
        subtitle_text='質問を入力して送信するだけで使えます．会話は自動保存されます．',
        default_banner_key='purple_light')
    if not sub:
        st.error('ログインしていません．')
        st.stop()
    # ------------------------------------------------------------
    # タイトル・サブタイトルの下に，共通形式の説明を表示する
    # 詳細説明の色は，このページのバナー設定に合わせる
    # ------------------------------------------------------------
    render_ai_chat_page_intro()
    # 使い方と詳細説明は，従来どおりページ上部の通常画面に表示する．
    render_ai_chat_help_expander(theme=theme, banner_key=banner)

    # ------------------------------------------------------------
    # 利用者の会話ジョブを読み込み，各工程を表示する
    # ------------------------------------------------------------
    root = initialize_state(projects_root, sub)
    job = render_job_selection(root)
    render_document_context(root, job)
    # 資料のセット・解除を反映した後に，検索可否を判断する．
    # 折りたたみを開かなくても，各設定の初期値は毎回用意される．
    provider, model, maximum, web, detailed = render_settings(root, job)
    render_conversation(root, job, provider, model, maximum,
                        projects_root, sub, app_dir.name, page_name,
                        web=web, detailed=detailed)

    # 通常は閉じておき，保存失敗時には退避・再保存の操作を見える状態にする．
    unsaved = st.session_state.get('chat800_notice', '').startswith('未保存です．')
    if job['messages'] or job.get('doc_context') or unsaved:
        with st.expander('会話をダウンロード', expanded=unsaved):
            render_downloads(root, job)
    if job.get('runs'):
        with st.sidebar:
            with st.expander('AI利用状況', expanded=False):
                render_usage(job, projects_root)
