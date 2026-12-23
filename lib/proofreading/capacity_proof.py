"""03専用。原文の連続区間を保持し、正常終了した範囲の指摘だけを採用する。"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import math
import re
from time import monotonic

from common_lib.ai.completion_status import ensure_text_response_completed, TextOutputLimitError
from common_lib.ai.errors import ProviderError
from openai import BadRequestError
from common_lib.ai.model_limits import get_text_model_limits
from common_lib.ai.routing_with_status import call_text_with_status
from common_lib.ai.token_budget import assess_text_budget, estimate_text_request_tokens
from common_lib.ai.usage_extract import extract_text_in_out_tokens
from common_lib.busy import busy_run
from common_lib.busy.apply_text_result import apply_text_result_to_busy

HEADER = "| 行 | 重要度 | 原文 | 修正案 | 理由 |"
RULE = "| --- | --- | --- | --- | --- |"
INSTRUCTION = (
    "次の原文を校正してください。文書の一部分の場合もあります。"
    "行番号は付け直さず，行欄には原文の [0001] のような番号を1つ記載してください。"
    "次の5列のMarkdown表だけを出力し，指摘がない場合も見出しと区切り行を返してください。"
    "セル内の縦線は全角の｜とし，1件を1行で記載してください。\n"
    + HEADER + "\n" + RULE + "\n\n【原文（行番号付き）】\n"
)


@lru_cache(maxsize=1)
def tokenizer():
    try:
        import tiktoken
        return tiktoken.get_encoding("o200k_base")
    except Exception:
        # 辞書の初回取得ができない環境では共通の文字種別概算を使う。
        return None


@dataclass(frozen=True)
class Part:
    text: str
    first: int = 1
    depth: int = 0

    @property
    def last(self):
        return self.first + self.text.count("\n") - int(self.text.endswith("\n"))

    def numbered(self):
        body = self.text.removesuffix("\n")
        return "\n".join(f"[{i:04d}] {line}" for i, line in enumerate(body.split("\n"), self.first))

    def split(self, pos, retry=False):
        if not 0 < pos < len(self.text):
            raise ValueError("これ以上分割できません。質問や追加指示を短くしてください。")
        left = self.text[:pos]
        depth = self.depth + int(retry)
        return Part(left, self.first, depth), Part(self.text[pos:], self.first + left.count("\n"), depth)


# 見出し・段落を優先する。切れ目を含めて左に残し、原文を失わない。
BOUNDARIES = [
    re.compile(r"\n(?=[ \t]*(?:第[0-9０-９一二三四五六七八九十百]+[章節]|#{1,6} |<ここから(?:表|見出し)>))"),
    re.compile(r"\n[ \t]*\n"), re.compile(r"\n"), re.compile(r"[。．！？]"),
]


def boundary(text, target, low, high):
    target = min(high, max(low, target))
    for pattern in BOUNDARIES:
        points = (m.end() for m in pattern.finditer(text, max(0, low-2))
                  if low <= m.end() <= high)
        pos = min(points, key=lambda n: abs(n-target), default=None)
        if pos is not None:
            return pos
    return target


class Planner:
    def __init__(self, key, system):
        self.provider, self.model = key.split(":", 1)
        self.system = system
        self.limits = get_text_model_limits(self.provider, self.model)
        if not self.limits:
            raise ValueError("選択したモデルの容量情報がありません。別のモデルを選択してください。")
        self.output = self.limits.output_tokens
        self.enc = tokenizer() if self.provider in ("openai", "azure") else None
        ceilings = [v for v in (self.limits.input_tokens,
                    self.limits.context_tokens - self.output if self.limits.context_tokens else None)
                    if v is not None]
        if not ceilings:
            raise ValueError("入力可能な容量を確認できません。")
        low, high = 0, min(ceilings)
        while low < high:
            mid = (low + high + 1) // 2
            state = assess_text_budget(provider=self.provider, model=self.model,
                        estimated_input_tokens=mid, max_output_tokens=self.output).state
            if state in ("within", "near"):
                low = mid
            else:
                high = mid - 1
        self.budget = low - 2048
        self.overhead = self.count("")
        self.capacity = self.budget - self.overhead
        if self.capacity < 1000:
            raise ValueError("追加プロンプトが長すぎます。短くしてから再度お試しください。")

    def count(self, numbered):
        prompt = INSTRUCTION + numbered
        if self.enc:
            return len(self.enc.encode_ordinary(self.system + "\n" + prompt))
        return estimate_text_request_tokens(system=self.system, prompt=prompt)

    def size(self, part):
        return self.count(part.numbered()) - self.overhead

    def plan(self, part, size=None):
        # 残りのトークン数から等分点を見積もり、実際の指示込み容量を再確認する。
        size = self.size(part) if size is None else size
        result = []
        while size > self.capacity:
            if len(part.text) < 2:
                raise ValueError("1文字も送信できません。追加指示を短くしてください。")
            count = math.ceil(size / self.capacity)
            target = size / count
            pos = max(1, len(part.text) // count)
            high = len(part.text) - 1
            low = 1
            for _ in range(5):
                amount = self.size(part.split(pos)[0])
                if abs(amount-target) < target * .01:
                    break
                if amount > target:
                    high = pos - 1
                else:
                    low = pos + 1
                if low > high:
                    break
                pos = min(high, max(low, round(pos * target / max(1, amount))))
            # 残りを予定回数に収められる範囲で、自然な区切りを優先。
            slack = max(0, self.capacity - target)
            margin = int(pos * min(.10, slack / target))
            cut = boundary(part.text, pos, max(1, pos-margin), min(len(part.text)-1, pos+margin))
            left, right = part.split(cut)
            right_size = self.size(right)
            if self.size(left) > self.capacity or right_size > (count-1)*self.capacity:
                # 段落の偏りなどで収まらないときは、入る最大の接頭部分を探す。
                lo, hi = 0, len(part.text)-1
                while lo < hi:
                    mid = (lo + hi + 1)//2
                    if self.size(part.split(mid)[0]) <= self.capacity:
                        lo = mid
                    else:
                        hi = mid-1
                left, right = part.split(lo)
                right_size = self.size(right)
            result.append(left)
            part = right
            size = right_size
        return result + [part]


def parse_rows(text, part):
    """不完全な表や範囲外の行番号を正常な校正結果に混ぜない。"""
    rows = []
    header = separator = False
    for raw in text.strip().splitlines():
        line = raw.strip()
        if not line or line in ("\x60\x60\x60", "\x60\x60\x60markdown", "\x60\x60\x60md"):
            continue
        line = line.removeprefix("|").removesuffix("|").replace(r"\|", "｜")
        cells = [x.strip() for x in line.split("|")]
        if len(cells) != 5:
            raise ValueError("校正表の列数が正しくありません。")
        if cells == ["行", "重要度", "原文", "修正案", "理由"]:
            header = True
            continue
        if header and all(re.fullmatch(r":?-+:?", c) for c in cells):
            separator = True
            continue
        number = re.fullmatch(r"\[?(\d+)\]?", cells[0])
        if not separator or not number or not cells[1] or not cells[4] or not any(cells[2:4]):
            raise ValueError("校正表の形式または行番号を確認できません。")
        n = int(number[1])
        if not part.first <= n <= part.last:
            raise ValueError(f"校正対象の範囲外の行番号（{n}）が返されました。")
        cells[0] = f"[{n:04d}]"
        rows.append((n, "| " + " | ".join(cells) + " |"))
    if not separator:
        raise ValueError("校正表の見出しを確認できません。")
    return rows


def capacity_error(exc):
    if isinstance(exc, TextOutputLimitError):
        return True
    if not isinstance(exc, (ProviderError, BadRequestError)):
        return False
    if getattr(exc, "status_code", None) in (401, 403, 429):
        return False
    return any(s in str(exc).lower() for s in (
        "context_length_exceeded", "maximum context length", "exceeds the context window",
        "input token count exceeds", "exceeds the maximum number of tokens allowed",
        "input is too long", "input too long", "input exceeds the context window",
    ))


@dataclass
class Job:
    pending: list[Part]
    done: int = 0
    rows: list = field(default_factory=list)
    records: list = field(default_factory=list)

    def total(self, key):
        values = [r.get(key) for r in self.records]
        return sum(values) if values and all(v is not None for v in values) else None

    def table(self):
        return "\n".join([HEADER, RULE] + [s for _, s in sorted(self.rows, key=lambda row: row[0])])

    def run(self, planner, *, busy_args, meta, progress):
        while self.pending:
            part = self.pending[0]
            numbered = part.numbered()
            if planner.count(numbered) > planner.budget:
                self.pending[:1] = planner.plan(part)
                continue
            progress(self.done, self.done + len(self.pending), part)
            record = {}
            started = monotonic()
            try:
                with busy_run(**busy_args, provider=planner.provider, model=planner.model,
                              task_type="text", meta=dict(meta, first_line=part.first,
                              last_line=part.last, retry_depth=part.depth,
                              max_output_tokens=planner.output)) as br:
                    record["run_id"] = br.run_id
                    self.records.append(record)
                    res = call_text_with_status(provider=planner.provider, model=planner.model,
                        system=planner.system, prompt=INSTRUCTION + numbered,
                        max_output_tokens=planner.output)
                    usage = apply_text_result_to_busy(br=br, res=res,
                        extract_text_in_out_tokens=extract_text_in_out_tokens)
                    record.update(input=usage.in_tokens, output=usage.out_tokens,
                                  jpy=getattr(usage.cost_obj, "jpy", None),
                                  usd=getattr(usage.cost_obj, "usd", None))
                    ensure_text_response_completed(res)
                    rows = parse_rows(res.text, part)
            except Exception as exc:
                if not capacity_error(exc):
                    raise
                if part.depth >= 4 or len(part.text) < 2:
                    raise ValueError("再分割しても容量内に収まりません。対象範囲を短くしてください。") from exc
                length = len(part.text)
                split = boundary(part.text, length//2, max(1, length//3), min(length-1, 2*length//3))
                self.pending[:1] = part.split(split, retry=True)
                continue
            finally:
                record["seconds"] = monotonic() - started
            self.rows.extend(rows)
            self.pending.pop(0)
            self.done += 1
