# -*- coding: utf-8 -*-
# /Users/macmini2025/projects/text_studio_project/
# text_studio_app/lib/ai_chat2/ui.py
# ============================================================
# AIチャットの各画面：選択・設定・前提文書・会話・出力・費用．
# AI実行はai_ops，永続保存はjobs/state，共通検索はcommon_libへ委譲する．
# ============================================================
import copy
import json
import streamlit as st
from common_lib.ui.model_picker import render_text_model_picker
from common_lib.ai.models import TEXT_MODEL_CATALOG, DEFAULT_TEXT_MODEL_KEY
from common_lib.ai.web_search_chat import safe_url
from common_lib.ai.types import CostResult
from common_lib.ui import render_run_summary_compact
from common_lib.io import read_doc_context_from_bytes, read_doc_context_from_text
from config.config import has_gemini_api_key
from lib.ai_chat2.jobs import (
    new_job, list_jobs, load_job, import_history, document_only_enabled,
    select_history_for_prompt, HistoryLimitError, cleared_history_job, download_basename,
    document_contexts, document_name, added_document_context, selected_document_contexts,
    validate_document_size, DocumentLimitError, DOCUMENT_FILE_MAX_CHARS, DOCUMENT_TOTAL_MAX_CHARS,
)
from lib.ai_chat2.exports import make_docx, make_pdf
from lib.ai_chat2.state import persist
from lib.ai_chat2.ai_ops import run_turn, input_limit_error_message


# ============================================================
# 初回は新規会話を用意する．過去の会話は必要なときだけ開く．
# 既存のsession_state名とジョブ形式を保ち，保存データを引き継ぐ．
# ============================================================
def render_job_selection(root):
    S = st.session_state
    if S.pop('chat800_switch_new', False):
        S['chat800_mode'] = '新規会話から作成'
        S['chat800_job_picker'] = None
    S.setdefault('chat800_mode', '新規会話から作成')

    def start_new_conversation():
        # 会話の作成操作は初回には不要．別の話題を始めるときだけ使う．
        S['chat800_new'] = new_job()
        S['chat800_mode'] = '新規会話から作成'
        S['chat800_job_picker'] = None
        S['chat800_draft_no'] += 1

    st.button('新しい会話を始める', key='chat800_create', on_click=start_new_conversation)
    with st.expander('過去の会話を開く', expanded=False):
        saved = list_jobs(root)
        if saved:
            # タイトルを見比べて選べるよう，過去の会話は5件ずつラジオ表示する．
            page_count = (len(saved) + 4) // 5
            page = min(max(int(S.get('chat800_jobs_page', 0)), 0), page_count - 1)
            S['chat800_jobs_page'] = page

            def change_history_page(offset):
                # ページ移動だけでは会話を切り替えない．ラジオを選んだときに開く．
                S['chat800_jobs_page'] = min(max(page + offset, 0), page_count - 1)
                S['chat800_job_picker'] = None

            previous, following = st.columns(2)
            previous.button('前へ', disabled=page == 0, key='chat800_jobs_previous',
                            on_click=change_history_page, args=(-1,))
            following.button('次へ', disabled=page == page_count - 1, key='chat800_jobs_next',
                             on_click=change_history_page, args=(1,))
            st.caption(f'{page + 1} / {page_count} ページ（全{len(saved)}件）')
            visible = saved[page * 5:(page + 1) * 5]
            by_id = {item['job_id']: item for item in visible}
            # 他画面で古い会話が削除されても，表示中の会話を勝手に切り替えない．
            if S.get('chat800_job_picker') not in by_id:
                S['chat800_job_picker'] = None

            def open_saved_conversation():
                selected = S.get('chat800_job_picker')
                if selected:
                    try:
                        loaded = load_job(root, selected)
                    except Exception as exc:
                        S['chat800_notice'] = f'会話を開けませんでした：{exc}'
                        return
                    S['chat800_saved'] = loaded
                    S['chat800_loaded_id'] = selected
                    S['chat800_mode'] = '保存済みジョブを選択'
                    S['chat800_draft_no'] += 1

            # 初期選択はなし．通常の新規会話は，過去の会話を選ばずに使える．
            st.radio('再開する会話', list(by_id), index=None,
                format_func=lambda key: f"{by_id[key]['title']}　｜ {by_id[key]['created_at'][:19].replace('T', ' ')}",
                key='chat800_job_picker', on_change=open_saved_conversation)
        else:
            st.caption('保存済みの会話はまだありません．下の入力欄から会話を始められます．')
        st.caption('会話は自動保存されます．作成順で最新20件を保持し，21件目の保存時に最も古い会話を削除します．')

    job = (S.get('chat800_saved') if S['chat800_mode'] == '保存済みジョブを選択'
           else S['chat800_new'])
    if job is None:
        # 更新前の画面状態が残っていても，質問できる新規会話へ戻す．
        S['chat800_mode'] = '新規会話から作成'
        job = S['chat800_new']
    if S.get('chat800_notice'):
        st.info(S['chat800_notice'])
        if not S['chat800_notice'].startswith('未保存です．'):
            S.pop('chat800_notice', None)
    if job['messages']:
        st.markdown('**現在の会話：' + job['title'] + '**')
    return job


# ============================================================
# 設定は初期値で動作し，変更する人だけサイドバーを開く．
# 文書設定後に呼び，文書限定と検索の有効・無効を同じ画面に反映する．
# ============================================================
def render_settings(root, job):
    S = st.session_state
    with st.sidebar:
        # 検索の切替は折りたたまず，サイドバー上部に常時表示する．
        # モデルを確定してから検索可否を判定するため，先に表示場所を確保する．
        search_controls = st.container()
        with st.expander('詳細設定', expanded=False):
            st.caption('通常は変更せずに使えます．')
            model_key = render_text_model_picker(title='使用モデル', catalog=TEXT_MODEL_CATALOG,
                session_key='chat800_model_key', default_key=DEFAULT_TEXT_MODEL_KEY,
                page_name='chat800', gemini_available=bool(has_gemini_api_key()))
            provider, model = model_key.split(':', 1)
            maximum = st.number_input('最大出力トークン', min_value=256, max_value=128000,
                                      value=32000, step=256, key='chat800_maximum')
            st.number_input('AIに送る会話の回数（今回を含む）', min_value=1,
                            max_value=6, value=3, step=1, key='chat800_conversation_count')
            st.caption('既定3回：過去2往復＋今回の質問を送ります．1回は今回の質問だけです．'
                       'チェックした前提文書は毎回送信します．保存する会話全体は削りません．')
            st.number_input('AIへ送る履歴の最大文字数', min_value=1000,
                            value=30000, step=1000, key='chat800_history_max_chars',
                            help='過去の質問・回答本文の合計文字数です．前提文書と今回の質問は含みません．'
                                 '上限を超える場合，古い往復から送信対象を外します．')
            try:
                history = select_history_for_prompt(job, int(S['chat800_conversation_count']),
                                                    int(S['chat800_history_max_chars']))
                st.caption(f"次の送信に使う履歴：過去{history['turns']}往復・{history['chars']:,}文字")
                if history['omitted_by_chars']:
                    st.caption(f"文字数の上限により古い{history['omitted_by_chars']}往復を送信対象から外しています．"
                               '画面・保存データの履歴は残ります．')
            except HistoryLimitError:
                # 送信できない理由は質問欄の近くに表示する．
                pass

        with search_controls:
            st.subheader('ネット検索')
            web, detailed = render_search_settings(job, provider)

        with st.expander('会話の管理', expanded=False):
            # 読み直しは自動では行わず，他画面で更新した場合に限り手動で使う．
            def reload_conversation():
                try:
                    loaded = load_job(root, job['job_id'])
                except Exception as exc:
                    S['chat800_notice'] = f'保存内容を読み直せませんでした：{exc}'
                    return
                job.clear()
                job.update(loaded)
                S['chat800_draft_no'] += 1
                S['chat800_notice'] = '保存済みの内容を読み直しました．'

            st.button('保存内容を読み直す', key='chat800_reload',
                      disabled=not job.get('revision'), on_click=reload_conversation,
                      help='別の画面で更新した会話を読み直します．入力中の質問はクリアされます．')

            def clear_conversation_history():
                cleared = cleared_history_job(job)
                # 保存が失敗した場合は，画面内の元の履歴も残す．
                if persist(root, cleared):
                    job.clear()
                    job.update(cleared)
                    S['chat800_draft_no'] += 1
                    S['chat800_notice'] = '会話履歴をクリアしました．前提文書と文書限定の設定は保持しています．'

            st.button('前提文書を残して会話履歴だけクリア',
                      key='chat800_clear_history_' + job['job_id'],
                      disabled=not job['messages'], on_click=clear_conversation_history,
                      help='現在の会話履歴を消去して保存します．必要な会話は先にダウンロードしてください．')
            st.divider()
            st.caption('会話履歴JSONの取り込み')
            upload = st.file_uploader('会話履歴JSON（18ページにも対応）', type=['json'], key='chat800_json')
            if st.button('新しい会話として取り込む', disabled=upload is None, key='chat800_import'):
                try:
                    restored = import_history(upload.getvalue())
                    if persist(root, restored):
                        S['chat800_new'] = restored
                        S['chat800_switch_new'] = True
                        S['chat800_draft_no'] += 1
                        st.rerun()
                except (ValueError, TypeError, KeyError) as exc:
                    st.error(f'JSONを取り込めませんでした：{exc}')
    return provider, model, int(maximum), web, detailed


# ============================================================
# 会話の参考資料を読み込み・保存する
# ============================================================
def render_document_context(root, job):
    S = st.session_state

    # 前提文書の操作と，使用中のファイル名をエクスパンダ内に表示する．
    with st.expander('前提文書（任意）'):
        sources = st.file_uploader('参考資料（複数選択できます）',
            type=['docx', 'pdf', 'txt', 'md', 'json'], accept_multiple_files=True,
            key='chat800_context_files_' + job['job_id'])
        pasted = st.text_area('前提文書の貼り付け', key='chat800_context_text_' + job['job_id'])

        # ------------------------------------------------------------
        # 前提文書のセット操作
        # アップロード・貼り付けだけでは、会話の前提文書に設定しない。
        # ボタンと説明を横に並べ、セット操作が必要なことを明示する。
        # ------------------------------------------------------------
        set_column, explanation_column = st.columns(
            [1, 3],
            vertical_alignment='center',
        )

        # 左側：文書を会話にセットするボタン
        with set_column:
            set_context = st.button(
                'この文書を会話にセット',
                key='chat800_context_set',
            )

        # 右側：アップロードだけでは使用されないことを常時表示する
        with explanation_column:
            st.markdown(
                '**アップロード・貼り付けだけでは、この文書は使用されません。** '
                '左のボタンで資料を追加します。下の一覧でチェックした資料だけをAIへ送ります。'
            )

        # ------------------------------------------------------------
        # ボタンを押した場合だけ、文書を読み込んでジョブへ保存する
        # 保存した文章を、以後の質問でAIへ送る前提文書として使用する
        # ------------------------------------------------------------
        if set_context:
            try:
                with st.spinner('前提文書を読み込み中…'):
                    # 全ファイルを読み終えてから反映する．途中で読めない資料が
                    # あった場合は，それまでのセット済み資料を変更しない．
                    contexts = []
                    for source in sources or []:
                        try:
                            ctx = read_doc_context_from_bytes(
                                file_name=source.name, data=source.getvalue(),
                                max_chars=DOCUMENT_FILE_MAX_CHARS,
                            )
                        except Exception as exc:
                            raise ValueError(f'{source.name}：{exc}') from exc
                        contexts.append(ctx.to_dict())
                    if pasted.strip():
                        ctx = read_doc_context_from_text(
                            raw_text=pasted,
                            kind='貼り付けテキスト',
                            max_chars=DOCUMENT_FILE_MAX_CHARS,
                        )
                        contexts.append(ctx.to_dict())
                    if not contexts:
                        raise ValueError(
                            '資料を選択するか，本文を入力してください．'
                        )

                    job['doc_context'] = added_document_context(job, contexts)
                    if persist(root, job):
                        st.success('資料をセットしました。新しい資料はすべてチェック済みです。')

            except Exception as exc:
                st.error(
                    f'前提文書を会話にセットできませんでした：{exc}'
                )

        documents = document_contexts(job)
        if documents:
            st.info('**セット済みの前提文書：チェックした資料をAIへ送ります**', icon='📄')

            def save_document_selection(document_id, widget_key):
                # チェックを外しても本文は削除しない．再チェック・再開で使える．
                items = document_contexts(job)
                for item in items:
                    if item['id'] == document_id:
                        item['enabled'] = bool(S.get(widget_key, False))
                job['doc_context'] = {'kind': '複数文書', 'documents': items}
                persist(root, job)

            for document in documents:
                key = 'chat800_document_selected_' + job['job_id'] + '_' + document['id']
                # 保存状態を正本にし，会話を開き直したときもチェックを再現する．
                S[key] = document['enabled']
                st.checkbox('**' + document_name(document) + '**', key=key,
                    on_change=save_document_selection, args=(document['id'], key))
                if (document.get('meta') or {}).get('truncated'):
                    st.warning(f'{document_name(document)}：先頭{DOCUMENT_FILE_MAX_CHARS:,}文字だけを使用します。'
                               '続きは読み込まれていません。')

            selected = selected_document_contexts(job)
            chars = sum(len(doc['text']) for doc in selected)
            st.caption(f'送信対象：{len(selected)}件 / セット済み{len(documents)}件・合計{chars:,}文字'
                       f'（送信上限{DOCUMENT_TOTAL_MAX_CHARS:,}文字）')
            if not selected:
                st.info('すべて未選択のため、前提文書は送信しません。文書限定の設定も一時的に無効です。')
            st.caption('チェックを外しても資料は保存されています。過去の会話は別に送信されます。'
                       '以前の資料についての会話も外したい場合は、会話履歴だけクリアしてください。')
            document_only_key = 'chat800_document_only_' + job['job_id']

            def save_document_only():
                job['document_only'] = bool(S.get(document_only_key, False))
                persist(root, job)

            # 切り替えはcallbackで先に保存．読み直したジョブの設定も表示に反映する．
            S[document_only_key] = job.get('document_only') is True
            st.checkbox(
                '文書にないことは推測せず「不明」と答える',
                key=document_only_key,
                on_change=save_document_only,
                help='資料を1件以上選び，この設定をONにした場合に文書限定で回答します．'
                     '設定はこの会話に保存され，文書限定中はネット検索が無効になります．',
            )
            def clear_document_context():
                job['doc_context'] = None
                job['document_only'] = False
                persist(root, job)

            st.button('前提文書を解除', key='chat800_context_clear',
                      on_click=clear_document_context)


# ============================================================
# 検索設定はサイドバー上部に，折りたたまず表示する．
# 文書限定中は一時的に検索をOFFにし，解除後は元の設定へ戻す．
# ============================================================
def render_search_settings(job, provider):
    S = st.session_state
    modes = ['ネット検索をしない', 'ネット検索をする', '詳細にネット検索する']
    mode_key = 'chat800_search_mode'
    previous_key = 'chat800_search_mode_before_disabled'

    # 初回は「ネット検索をしない」．以後は利用者が選んだモードを保つ．
    if S.get(mode_key) not in modes:
        S[mode_key] = modes[0]

    document_only = document_only_enabled(job)
    search_available = provider in ('openai', 'gemini') and not document_only

    # 文書限定中・検索非対応モデルでは「しない」に固定し，選択変更を無効にする．
    # 制限解除後は，固定する前に選んでいたモードへ戻す．
    if not search_available:
        S.setdefault(previous_key, S[mode_key])
        S[mode_key] = modes[0]
    else:
        previous_mode = S.pop(previous_key, None)
        if previous_mode in modes:
            S[mode_key] = previous_mode

    mode = st.radio(
        '検索方法', modes, index=0,
        key=mode_key,
        disabled=not search_available,
        label_visibility='collapsed',
    )

    # 既存のAI呼び出しへ渡す2つの値に変換する．
    # 通常検索は(True, False)，詳細検索は(True, True)，検索なしは(False, False)．
    web = bool(search_available and mode != modes[0])
    detailed = bool(web and mode == modes[2])

    if document_only:
        st.caption('文書にないことを推測しない設定のため、ネット検索はできません。')
    elif not search_available:
        st.caption('ネット検索はOpenAIまたはGeminiで利用できます．')
    elif web:
        st.caption(
            '詳細検索：複数の情報源を調べます．参考URL一覧の件数は制限しません．'
            if detailed
            else '通常検索：関連する情報を調べます．参考URL一覧は最大10件です．'
        )

    return web, detailed


# ============================================================
# 通常画面は会話と質問欄を中心にする．設定操作なしで送信できる．
# ============================================================
def render_conversation(root, job, provider, model, maximum, projects_root, user_sub, app_name, page_name,
                        *, web=False, detailed=False):
    S = st.session_state
    # 検索を使う場合だけ，質問欄のある画面にも状態を表示する．
    if web:
        st.caption('ネット検索：ON（詳細）' if detailed else 'ネット検索：ON')

    # ------------------------------------------------------------
    # 保存した会話と出典を表示する
    # ------------------------------------------------------------
    for msg in job['messages']:
        with st.chat_message(msg['role']):

            # ------------------------------------------------------------
            # AI回答の先頭タイトル：通常サイズの太字で表示する
            # 保存済みの本文や，本文中の見出しは変更しない
            # ------------------------------------------------------------
            content = msg['content']

            if msg['role'] == 'assistant':
                first_line, separator, body = content.partition('\n')

                if first_line.startswith('# '):
                    title = first_line[2:].strip()
                    content = f"**{title}**"

                    if separator:
                        content += '\n\n' + body

            st.markdown(content)
            info = msg.get('search') or {}
            sources = info.get('sources') or []
            if sources and not info.get('sources_in_text'):
                st.markdown("**参考にしたネット情報**")
                for number, source in enumerate(sources, 1):
                    url = source.get('url', '')
                    if safe_url(url):
                        title = source.get('title') or url
                        st.link_button(f"{number}．{title}", url)
                        st.caption(url)
            if info.get('requested'):
                st.caption('検索実行確認済み' if info.get('performed') else '検索実行を確認できませんでした')
                if info.get('note'):
                    st.warning(info['note'])

                # Googleが返した検索候補HTMLは加工せず，独立したiframeで表示する．
                if info.get('search_suggestions'):
                    import streamlit.components.v1 as components
                    components.html(info['search_suggestions'], height=200, scrolling=True)

    conversation_count = int(S.get('chat800_conversation_count', 3))
    history_max_chars = int(S.get('chat800_history_max_chars', 30000))
    history_error = False
    try:
        select_history_for_prompt(job, conversation_count, history_max_chars)
    except HistoryLimitError as exc:
        history_error = True
        st.warning(str(exc) + ' サイドバーの「詳細設定」で変更できます．')

    # 資料の合計超過はAPI呼出し前に止める．資料を黙って除外・短縮しない．
    document_error = False
    try:
        validate_document_size(job)
    except DocumentLimitError as exc:
        document_error = True
        st.warning(str(exc))

    question = st.text_area('追加の質問・指示' if job['messages'] else '質問・指示',
                           key=f"chat800_draft_{job['job_id']}_{S['chat800_draft_no']}", height=120)
    if st.button('送信', type='primary', key='chat800_send', disabled=history_error or document_error):
        if not question.strip():
            st.warning('質問・指示を入力してください．')
        else:
            progress = st.progress(0, text='会話履歴を準備中…')
            try:
                progress.progress(15, text='Web検索・回答生成中…' if web else '回答生成中…')
                with st.spinner('Web検索・回答を作成しています…' if web else '回答を作成しています…'):
                    run_turn(root=root, job=job, question=question.strip(),
                             provider=provider, model=model, maximum=maximum, web=web,
                             detailed=detailed,
                             conversation_count=conversation_count,
                             history_max_chars=history_max_chars,
                             projects_root=projects_root, user_sub=user_sub,
                             app_name=app_name, page_name=page_name)
                progress.progress(85, text='会話を保存中…')
                ok = persist(root, job)
                progress.progress(100, text='保存しました．' if ok else '回答生成済み・保存は未完了です．')
                S['chat800_draft_no'] += 1
                st.rerun()
            except Exception as exc:
                progress.empty()
                # AI側のトークン超過でも入力欄・資料・会話は保持する．自動再送しない．
                st.error(input_limit_error_message(exc) or f'処理を完了できませんでした：{exc}')


# ============================================================
# JSON保存とWord・PDFダウンロードを表示する
# ============================================================
def render_downloads(root, job):
    st.caption('会話全体を，必要な形式でダウンロードできます．')
    # クリックまで文書を生成せず，描画時点の会話を独立したコピーで渡す．
    snapshot = copy.deepcopy(job)
    filename = download_basename(snapshot)
    st.caption('ファイル名には日本時間の日時を付けます．使用モデルはWord・PDFの本文に記載します．')
    word_column, pdf_column = st.columns(2)
    word_column.download_button('Wordをダウンロード', lambda: make_docx(snapshot),
        file_name=filename + '.docx',
        mime='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        disabled=not job['messages'], on_click='ignore', key='chat800_dl_docx')
    pdf_column.download_button('PDFをダウンロード', lambda: make_pdf(snapshot),
        file_name=filename + '.pdf', mime='application/pdf',
        disabled=not job['messages'], on_click='ignore', key='chat800_dl_pdf')
    payload = json.dumps(job, ensure_ascii=False, indent=2).encode('utf-8')
    st.download_button('JSONをダウンロード', payload,
        file_name=filename + '.json', mime='application/json',
        on_click='ignore', key='chat800_download_json')
    if st.session_state.get('chat800_notice', '').startswith('未保存です．'):
        if st.button('自動保存を再試行', key='chat800_retry_save'):
            if persist(root, job):
                st.session_state.pop('chat800_notice', None)
                st.success('保存しました．')


# ============================================================
# 直近1回分のAI利用状況を表示する
# ============================================================
def render_usage(job, projects_root):
    # ------------------------------------------------------------
    # AI利用状況：直近1回分だけ表示する
    # 保存済みの実行ログはすべて保持する
    # ------------------------------------------------------------
    st.caption('直近1回分の利用状況です．')

    for run in job.get('runs', [])[-1:]:
        info = run.get('search') or {}
        if 'history_turns' in run and 'history_chars' in run:
            st.caption(f"送信した履歴：過去{run['history_turns']}往復・{run['history_chars']:,}文字")
        render_run_summary_compact(projects_root=projects_root, run_id=run['run_id'], model=run['model'],
            in_tokens=run.get('in_tokens'), out_tokens=run.get('out_tokens'),
            cost=CostResult(**run['cost']) if run.get('cost') else None,
            note=run.get('note', ''), show_divider=False)
        if info.get('requested'):
            text_fee = info.get('text_usd')
            search_fee = info.get('estimated_search_usd')
            total_fee = info.get('total_usd')
            fmt = lambda value: f'${value:.6f}' if value is not None else '不明'
            st.caption(f"本文 {fmt(text_fee)} ／ 検索 {fmt(search_fee)} ／ 合計 {fmt(total_fee)}"
                       f" ／ 検索実行数 {info.get('calls') if info.get('calls') is not None else '不明'}")
            st.caption(info.get('cost_kind', '') + '・単価確認日 ' + info.get('pricing_date', ''))


