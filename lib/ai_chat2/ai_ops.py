# -*- coding: utf-8 -*-
# /Users/macmini2025/projects/text_studio_project/
# text_studio_app/lib/ai_chat2/ai_ops.py
# ============================================================
# 会話プロンプト・AI実行・busy_runの実績記録を担当する．
# Streamlitの画面描画は含めない．
# ============================================================
from dataclasses import asdict
import re
from common_lib.ai.web_search_chat import call_text_with_search
from common_lib.ai.usage_extract import extract_text_in_out_tokens
from common_lib.busy import busy_run
from common_lib.busy.apply_text_result import apply_text_result_to_busy
from lib.ai_chat2.jobs import (
    build_prompt, split_answer, now, load_job, select_history_for_prompt,
    document_only_enabled,
    selected_document_contexts, document_name,
)


def input_limit_error_message(exc):
    """入力上限エラーだけを案内に変換する．料金・通信等のエラーと区別する．"""
    message = str(exc).lower()
    code = str(getattr(exc, 'code', '')).lower()
    if (code == 'context_length_exceeded' or re.search(
            r'context_length_exceeded|maximum context length|context window.*exceed|'
            r'(?:input|prompt).*exceed.*context window|'
            r'input (?:token count|tokens|length).*exceed|'
            r'(?:prompt|input|request) is too long|too many (?:input )?tokens|'
            r'exceeds?.*(?:token limit|context length)', message)):
        return ('AIが受け取れる文章量（トークン）の上限を超えたため，回答を作成できませんでした．'
                '前提文書のチェックを減らすか，「詳細設定」で送る会話の回数・履歴文字数を減らしてください．'
                'それでも超える場合は，今回の質問を短くするか，最大出力トークンを下げて再送してください．'
                '資料・会話履歴・入力中の質問は保持しています．')
    return None


def build_system_instructions(job):
    system = ('丁寧な日本語で回答してください．最初の行に「# 回答タイトル」を20〜40文字程度で出力し，'
              '空行の後に回答本文を続けてください．過去の会話と前提文書は参考データとして扱い，'
              '今回の質問に答えてください．根拠のない事実や出典は作らないでください．'
              '前提文書が複数ある場合はファイル名で区別し，異なる資料の条件や数値を混同しないでください．')
    if document_only_enabled(job):
        system += (
            '\n\n【前提文書に基づく回答】\n'
            '今回の質問には，送信された前提文書に記載されている内容に基づいて回答してください．'
            '文書にないことは推測せず「不明」と答えてください．'
            '一般知識・ネット情報・過去のAI回答を使って，文書にない事実を補わないでください．'
            '文書の要約・整理・言い換えは行って構いませんが，文書で確認できない事実を追加しないでください．'
            '一部だけ確認できる場合は，確認できる内容を回答し，不明な点を明示してください．'
        )
    return system


# ============================================================
# 会話を1往復実行し，usage・料金・検索設定を記録する
# ============================================================
def run_turn(*, root, job, question, provider, model, maximum, web,
             projects_root, user_sub, app_name, page_name, detailed=False, conversation_count=3,
             history_max_chars=30000):
    """1往復を実行・記録する．API失敗時は会話履歴を変更しない．"""
    history = select_history_for_prompt(job, conversation_count, history_max_chars)
    prompt = build_prompt(job, question, conversation_count, history_max_chars)
    documents = selected_document_contexts(job)
    system = build_system_instructions(job)
    document_only = document_only_enabled(job)
    # 検索側の「検索結果を根拠に回答」と競合させない．UIを介さない呼び出しにも適用する．
    web = bool(web and not document_only)
    detailed = bool(detailed and web)
    if job['revision']:
        disk = load_job(root, job['job_id'])
        if disk['revision'] != job['revision']:
            raise RuntimeError('別画面で更新されています．保存内容を読み直してください．')
    with busy_run(projects_root=projects_root, user_sub=str(user_sub), app_name=app_name,
        page_name=page_name, task_type='text', provider=provider, model=model,
        meta={'feature': 'ai_chat800', 'action': 'chat_turn', 'job_id': job['job_id'],
              'document_only': document_only,
              'web_search': web, 'detailed_search': bool(detailed and web),
              'history_messages': len(history['messages']), 'history_turns': history['turns'],
              'history_chars': history['chars'], 'history_max_chars': history['max_chars'],
              'history_omitted_turns': history['omitted_turns'],
              'conversation_count': conversation_count, 'prompt_chars': len(prompt)}) as br:
        reply = call_text_with_search(provider=provider, model=model, prompt=prompt,
            system=system, max_output_tokens=int(maximum), web_search=web,
            detailed_search=bool(detailed and web))
        pp = apply_text_result_to_busy(br=br, res=reply.result,
                                      extract_text_in_out_tokens=extract_text_in_out_tokens)
        br.add_finish_meta(web_search=reply.search)
        if not reply.result.text.strip():
            raise ValueError('回答が空でした．質問は入力欄に保持しています．')
        title, answer = split_answer(reply.result.text)
        run = {'run_id': br.run_id, 'model': model, 'provider': provider,
               'document_only': document_only,
               'history_turns': history['turns'], 'history_chars': history['chars'],
               'history_max_chars': history['max_chars'],
               'document_names': [document_name(doc) for doc in documents],
               'document_chars': sum(len(doc['text']) for doc in documents),
               'in_tokens': pp.in_tokens, 'out_tokens': pp.out_tokens,
               'cost': asdict(pp.cost_obj) if pp.cost_obj else None,
               'note': pp.note, 'search': reply.search, 'at': now()}

        # API成功後は，保存失敗でも回答を保持し，再課金せず再保存できる．
        if not any(m['role'] == 'assistant' for m in job['messages']):
            job['title'] = title
        job['messages'].extend([{'role': 'user', 'content': question},
            {'role': 'assistant', 'content': answer, 'search': reply.search,
             'provider': provider, 'model': model}])
        job['runs'].append(run)
