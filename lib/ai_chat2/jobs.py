# -*- coding: utf-8 -*-
# /Users/macmini2025/projects/text_studio_project/
# text_studio_app/lib/ai_chat2/jobs.py
# ============================================================
# AIチャットのジョブ：利用者ごとに最新20件（作成順）を保持する．
# JSONは原子的に保存し，同時更新はrevisionで検出する．
# ============================================================
import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo


def now():
    return datetime.now(ZoneInfo('Asia/Tokyo')).isoformat(timespec='microseconds')


def user_dir(storage_root: Path, user: str) -> Path:
    username = re.sub(r'[^0-9A-Za-z_-]+', '_', user.strip()).strip('_') or 'anonymous'
    return storage_root / username / 'text_studio_app' / 'ai_chat800'


def new_job():
    stamp = now()
    return {'schema': 'chat_history_v2', 'job_id': 'job_' + uuid4().hex,
            'title': '新しい会話', 'created_at': stamp, 'updated_at': stamp,
            'messages': [], 'doc_context': None, 'document_only': False,
            'runs': [], 'revision': 0}


# ============================================================
# 複数の前提文書．保存する一覧と，今回AIへ送る選択中の一覧を区別する．
# 旧800・18の単一doc_contextも，読取り時に1件の一覧として引き継ぐ．
# ============================================================
DOCUMENT_FILE_MAX_CHARS = 15000
DOCUMENT_TOTAL_MAX_CHARS = 30000


def document_name(context):
    name = (context.get('meta') or {}).get('source_name')
    return name if isinstance(name, str) and name and name != 'pasted' else '貼り付けテキスト'


def _document_id(context):
    # 同じ名前・同じ本文を繰り返しセットしても重複させない．
    value = json.dumps([document_name(context), context.get('kind'), context['text']], ensure_ascii=False)
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def document_contexts(job):
    """保存形式を検証して一覧を返す．旧データ自体はここで書き換えない．"""
    context = job.get('doc_context')
    if context is None:
        return []
    if not isinstance(context, dict):
        raise ValueError('前提文書の形式が不正です．')
    documents = context.get('documents') if 'documents' in context else [context]
    if not isinstance(documents, list):
        raise ValueError('前提文書の一覧形式が不正です．')
    result = []
    seen = set()
    for item in documents:
        if (not isinstance(item, dict) or not isinstance(item.get('text'), str)
                or not isinstance(item.get('kind'), str)
                or not isinstance(item.get('meta') or {}, dict)
                or ('enabled' in item and not isinstance(item['enabled'], bool))):
            raise ValueError('前提文書の形式またはチェック状態が不正です．')
        doc = copy.deepcopy(item)
        doc['id'] = _document_id(doc)
        doc['enabled'] = item.get('enabled', True)
        if doc['id'] not in seen:
            result.append(doc)
            seen.add(doc['id'])
    return result


def added_document_context(job, contexts):
    """既存資料を保持して追加する．新規資料だけを既定でチェックONにする．"""
    documents = document_contexts(job)
    seen = {doc['id'] for doc in documents}
    for context in contexts:
        doc = document_contexts({'doc_context': context})[0]
        if doc['id'] not in seen:
            doc['enabled'] = True
            documents.append(doc)
            seen.add(doc['id'])
    return {'kind': '複数文書', 'documents': documents}


def selected_document_contexts(job):
    # 全OFFなら空の一覧．旧文書へ戻す等の補完は行わない．
    return [doc for doc in document_contexts(job) if doc['enabled'] and doc['text'].strip()]


class DocumentLimitError(ValueError):
    pass


def validate_document_size(job):
    """文字数はアプリ側の上限であり，各AIのトークン上限の保証ではない．"""
    chars = sum(len(doc['text']) for doc in selected_document_contexts(job))
    if chars > DOCUMENT_TOTAL_MAX_CHARS:
        raise DocumentLimitError(
            f'選択中の前提文書は合計{chars:,}文字で，上限{DOCUMENT_TOTAL_MAX_CHARS:,}文字を超えています．'
            '「前提文書（任意）」で送信する資料のチェックを減らしてください．'
            '送信は停止しています．セット済みの資料は保持しています．')
    return chars


def document_only_enabled(job):
    """全OFFのときは設定を保存したまま文書限定を一時的に無効にする．"""
    return job.get('document_only') is True and bool(selected_document_contexts(job))


@contextmanager
def _lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.jobs.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _path(root, job_id):
    if not re.fullmatch(r'job_[0-9a-f]{32}', job_id):
        raise ValueError('ジョブIDが不正です．')
    path = root / job_id
    if path.is_symlink():
        raise ValueError('リンク先のジョブは読み書きしません．')
    return path / 'job.json'


def list_jobs(root):
    result = []
    for path in root.glob('job_*/job.json'):
        if path.parent.is_symlink() or path.is_symlink():
            continue
        try:
            job = json.loads(path.read_text(encoding='utf-8'))
            if _path(root, job['job_id']) == path and job.get('schema') == 'chat_history_v2':
                result.append(job)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(result, key=lambda j: j['created_at'], reverse=True)


def load_job(root, job_id):
    path = _path(root, job_id)
    if path.is_symlink():
        raise ValueError('リンク先のファイルは読みません．')
    return json.loads(path.read_text(encoding='utf-8'))


def save_job(root, job):
    with _lock(root):
        path = _path(root, job['job_id'])
        if path.is_symlink():
            raise ValueError('リンク先のファイルには保存しません．')
        if path.exists():
            disk = json.loads(path.read_text(encoding='utf-8'))
            if disk.get('revision') != job.get('revision'):
                raise RuntimeError('別画面で会話が更新されています．JSONをダウンロードしてから，保存済みジョブを選び直してください．')
        elif job.get('revision', 0) > 0:
            raise RuntimeError('このジョブは保持件数の対象外になりました．JSONをダウンロードし，新規ジョブとして取り込んでください．')
        saved = copy.deepcopy(job)
        saved['revision'] = job.get('revision', 0) + 1
        saved['updated_at'] = now()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                json.dump(saved, out, ensure_ascii=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        job.update(saved)
        deleted = []
        for old in list_jobs(root)[20:]:
            old_path = _path(root, old['job_id']).parent
            shutil.rmtree(old_path)
            deleted.append(old['title'])
        return deleted


def import_history(raw):
    obj = json.loads(raw.decode('utf-8-sig'))
    msgs = obj.get('messages') if isinstance(obj, dict) else obj
    if not isinstance(msgs, list) or any(
        not isinstance(m, dict) or m.get('role') not in ('user', 'assistant', 'system')
        or not isinstance(m.get('content'), str) for m in msgs
    ):
        raise ValueError('messagesの形式が不正です．18ページのJSONも取り込めます．')
    job = new_job()
    # 取り込み元のjob_id/revision/実行ログは信頼せず，新しいジョブを作る．
    job['messages'] = []
    for msg in msgs:
        clean = {'role': msg['role'], 'content': msg['content']}
        # 回答に使用したモデルは，出力文書の本文に記載するため引き継ぐ．
        for field in ('model', 'provider'):
            if isinstance(msg.get(field), str):
                clean[field] = msg[field][:120]
        search = msg.get('search')
        if isinstance(search, dict):
            # アップロードJSON由来のHTML・料金・検索済み表示は再利用しない．
            sources = search.get('sources') or []
            clean['search'] = {'sources': [s for s in sources if isinstance(s, dict)
                and isinstance(s.get('title'), str) and isinstance(s.get('url'), str)]}
        job['messages'].append(clean)
    if isinstance(obj, dict):
        ctx = obj.get('doc_context')
        document_contexts({'doc_context': ctx})  # 単一・複数の双方を検証する．
        job['doc_context'] = ctx
        # 旧形式には設定がないためOFF．文字列の "false" 等はONにしない．
        job['document_only'] = obj.get('document_only') is True
        # 全OFFでも設定を保持し，再チェックしたときに文書限定を復元する．
        job['document_only'] = job['document_only'] and bool(document_contexts(job))
        job['title'] = str(obj.get('title') or '取り込んだ会話')[:80]
        # 旧800ではモデル情報が実行ログにだけある．料金等のログは取り込まない．
        answers = [m for m in job['messages'] if m['role'] == 'assistant']
        for message, (provider, model) in zip(answers, answer_models(obj)):
            if model != 'モデル不明':
                message.update(provider=provider, model=model)
    return job


def split_answer(text):
    lines = text.strip().splitlines()
    if not lines:
        raise ValueError('回答が空でした．')
    head = lines[0].lstrip('# ').strip()
    # タイトルを生成させるが，形式が守られなくても回答を捨てない．
    title = re.sub(r'^(タイトル|題名)\s*[:：]\s*', '', head).strip()[:80]
    return title or 'AIとの会話', text.strip()


class HistoryLimitError(ValueError):
    def __init__(self, required_chars, max_chars):
        self.required_chars = required_chars
        self.max_chars = max_chars
        super().__init__(
            f'最新の1往復は{required_chars:,}文字あり，履歴の上限{max_chars:,}文字を超えています．'
            f'「AIへ送る履歴の最大文字数」を{required_chars:,}文字以上に増やしてください．'
            '過去の会話が不要な場合は，会話の回数を1にできます．'
            '文章を途中で切らず，送信を停止しています．')


def select_history_for_prompt(job, conversation_count=3, max_chars=30000):
    """新しい完了往復を優先し，本文文字数と往復数の両方に収める．"""
    count = int(conversation_count)
    if not 1 <= count <= 6:
        raise ValueError('AIに送る会話の回数は1〜6で指定してください．')
    limit = int(max_chars)
    if limit <= 0:
        raise ValueError('履歴の最大文字数は1以上で指定してください．')
    turns = []
    pending = None
    for message in job['messages']:
        if message['role'] == 'user':
            pending = message
        elif message['role'] == 'assistant' and pending is not None:
            turns.append([pending, message])
            pending = None
    candidates = turns[-(count - 1):] if count > 1 else []
    selected = []
    chars = 0
    for turn in reversed(candidates):
        turn_chars = sum(len(m['content']) for m in turn)
        if chars + turn_chars > limit:
            if not selected:
                raise HistoryLimitError(turn_chars, limit)
            break
        selected.append(turn)
        chars += turn_chars
    selected.reverse()
    return {
        'messages': [{'role': m['role'], 'content': m['content']}
                     for turn in selected for m in turn],
        'turns': len(selected), 'chars': chars, 'max_chars': limit,
        'omitted_turns': len(turns) - len(selected),
        'omitted_by_chars': len(candidates) - len(selected),
    }


def history_for_prompt(job, conversation_count=3, max_chars=30000):
    return select_history_for_prompt(job, conversation_count, max_chars)['messages']


def build_prompt(job, question, conversation_count=3, max_chars=30000):
    validate_document_size(job)
    # 未選択の本文・名前・メタデータを送らず，選択した資料を名前付きで渡す．
    documents = [{'ファイル名': document_name(doc), 'text': doc['text']}
                 for doc in selected_document_contexts(job)]
    return json.dumps({'前提文書': documents,
                       'これまでの会話': history_for_prompt(job, conversation_count, max_chars),
                       '今回の質問': question}, ensure_ascii=False)


def cleared_history_job(job):
    """保存成功後に差し替える候補．前提文書・設定・ジョブID・タイトルは保持する．"""
    cleared = copy.deepcopy(job)
    cleared['messages'] = []
    cleared['runs'] = []
    return cleared


def answer_models(job):
    """各回答の使用モデル．旧形式は回答と実行記録の対応が分かる範囲で補う．"""
    answers = [m for m in (job.get('messages') or [])
               if isinstance(m, dict) and m.get('role') == 'assistant']
    runs = job.get('runs')
    runs = runs if isinstance(runs, list) else []
    result = []
    for index, answer in enumerate(answers):
        # 旧800で回答数と実行記録数が同じ場合は，生成順で対応付けられる．
        record = runs[index] if len(runs) == len(answers) else None
        if record is None and index == len(answers) - 1 and runs:
            record = runs[-1]
        value = ('', 'モデル不明')
        for source in (answer, record):
            if isinstance(source, dict) and isinstance(source.get('model'), str) and source['model'].strip():
                provider = source.get('provider')
                value = (' '.join(provider.split())[:120] if isinstance(provider, str) else '',
                         ' '.join(source['model'].split())[:120])
                break
        result.append(value)
    return result


def last_answer_model(job):
    models = answer_models(job)
    return models[-1] if models else ('', '未使用')


def download_basename(job, at=None):
    """ファイル名は日本時間の日時と文書名．使用モデルは文書本文へ記載する．"""
    stamp = (at or datetime.now(ZoneInfo('Asia/Tokyo'))).astimezone(
        ZoneInfo('Asia/Tokyo')).strftime('%Y%m%d_%H%M')
    return f'{stamp}_AIチャット'
