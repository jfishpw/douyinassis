# -*- coding: utf-8 -*-
"""AI 互动模块（独立于主循环，默认关闭，不影响现有四个循环）。

功能组成：
  1. LLMClient：调用 OpenAI 兼容接口（B 机 llama-server 或云端 API），支持 SSE 流式读取、视觉图片、无视觉自动降级
  2. 弹幕采集：从直播页 DOM 读取最近弹幕（用户昵称 + 正文），并过滤本账号自己刚发过的内容（防 AI 自我对话死循环）
  3. 触发与节流（AIOrchestrator，纯逻辑）：弹幕问题驱动为主、冷却 + 每分钟上限 + 单条字数限制
  4. 反馈通道：默认发到公屏（走已登录账号的现有 send_comment），同时写 reply.txt 供 OBS/场控备用
  5. ASR 来源可切换：Windows 实时辅助字幕（默认）或 sherpa-onnx 流式识别（WASAPI 回环采集系统声音）
"""
import base64
import collections
import difflib
import glob
import io
import json
import os
import queue
import random
import re
import threading
import time
from datetime import datetime

import requests

# 默认系统提示词：照稿直播场景下做弹幕答疑 + 主播互动；不需要回答时输出 [NONE]
DEFAULT_SYSTEM_PROMPT = (
    '你是直播间的场控助手，通过弹幕和主播、观众互动。规则：\n'
    '1. 优先回答观众的提问（价格/款式/怎么买/尺码/售后等），回答观众问题时保留问题里的信息。输入里若给出提问者昵称，不要复述整句。2. 也可以简短接主播的话茬或补充商品信息，像真人场控一样自然口语化，不要像客服公告。3. 每条不超过 {max_chars} 字，只输出一条回复文本，不要引号、不要换行、不要加"回复："前缀。4. 主播正常照稿念稿、弹幕没有明确问题时，只输出 [NONE]，不要硬接话。'
)

STREAMER_SYSTEM_PROMPT = (
    '你是直播间里一位真实、懂行的热心老粉，负责跟主播互动：回应主播刚说的话、点评正在讲的商品。规则：\n'
    '1. 必须紧扣「主播刚才说」里的具体细节（如材质、线材、珠子/钻、颜色、做工、尺寸、价格、活动）来说，不准套空泛穿搭模板（例如卖手机链不要反复说配白衣服、拍照大片感）。'
    '2. 角度要不断变化，每次挑一个刚没提过的角度：材质工艺细节 / 实际使用功能（如挂手腕防摔、拿手机方便）/ 搭配场景（如配什么颜色的手机壳）/ 送礼对象 / 向主播自然接一句相关的小问题（如“不锈钢线洗澡戴着会掉色吗”）。'
    '3. 输入里若列出「你最近已经发过的弹幕」，严禁重复它们的意思、开头句式和结尾词，不要换汤不换药。少用“绝了/大片感/闭眼入/拿捏”等烂大街套话。'
    '4. 绝对不要回答其他观众的弹幕，不要 @任何人，不要照抄主播原句，不要自问自答式地给自己捧场。'
    '5. 商品参数/价格只按主播刚说的、商品资料和画面明确信息说，没把握的不要编具体数字。'
    '6. 每条不超过 {max_chars} 字，口语化像真人打字，只输出一句弹幕正文，不要引号、不要换行、不要加前缀。'
    '7. 如果主播只是在闲聊、喊口号或确实没有值得接的内容，只输出 [NONE]。'
)

# 弹幕中常见的"提问/求购"信号，用于判断值不值得触发 AI 回复
DEFAULT_TRIGGER_KEYWORDS = [
    '?', '？', '多少', '价格', '多少钱', '几块', '怎么买', '咋买', '链接', '小黄车',
    '尺码', '码数', '尺寸', '多大', '多高', '几号', '编码', '哪一款', '哪个', '哪款',
    '颜色', '材质', '发货', '包邮', '运费', '退换', '售后', '优惠', '券',
]


# ---------------- LLM 客户端 ----------------

class LLMClient:
    """OpenAI 兼容的 HTTP 客户端（B 机 llama-server / 云端 OpenAI 兼容服务）。"""

    def __init__(self, api_base, api_key='', model='qwen3-vl-8b', timeout=45, log_fn=print, thinking_mode='off'):
        self.api_base = (api_base or '').strip().rstrip('/')
        self.api_key = (api_key or '').strip()
        self.model = model or 'qwen3-vl-8b'
        self.timeout = float(timeout or 45)
        self.thinking_mode = thinking_mode or 'off'
        self.log = log_fn
        self._vision_unsupported = False
        self.last_meta = {}

    def endpoint(self):
        """允许用户填 域名:8080、:8080/v1 或完整的 /v1/chat/completions，三种都能用。"""
        base = self.api_base
        if base.endswith('/chat/completions'):
            return base
        if not base.endswith('/v1'):
            base += '/v1'
        return base + '/chat/completions'

    def _headers(self):
        h = {'Content-Type': 'application/json'}
        if self.api_key:
            h['Authorization'] = 'Bearer ' + self.api_key
        return h

    def chat_stream(self, messages, max_tokens=96, temperature=0.6, disable_thinking=False):
        """流式请求并拼成完整正文返回 (文本, 首字延迟秒数)。
        只收 delta.content（思考内容只计入 last_meta 不混入正文）；附带 finish_reason 供诊断空正文原因。"""
        payload = {
            'model': self.model,
            'messages': messages,
            'stream': True,
            'max_tokens': int(max_tokens),
            'temperature': float(temperature),
        }
        if disable_thinking:
            # 实测 OpenAI 兼容网关（含支持 thinking 参数的平台）用该字段可真正关闭推理；
            # 不识别的本地 llama.cpp 会忽略未知 JSON 字段，无副作用。
            payload['thinking'] = {'type': 'disabled'}
        t0 = time.time()
        ttft = None
        parts = []
        reason_chars = 0
        finish_reason = None
        self.last_meta = {'thinking_disabled_param': bool(disable_thinking)}
        resp = requests.post(self.endpoint(), headers=self._headers(), json=payload,
                             stream=True, timeout=self.timeout)
        try:
            if resp.status_code >= 400:
                body = resp.text[:200] if resp.text else ''
                raise RuntimeError(f'HTTP {resp.status_code} {body}')
            for raw_line in resp.iter_lines():
                if isinstance(raw_line, bytes):
                    raw_line = raw_line.decode('utf-8', errors='replace')
                if not raw_line:
                    continue
                line = raw_line.strip()
                if line.startswith('data:'):
                    line = line[5:].strip()
                elif not line.startswith('{'):
                    # 忽略 SSE 的 id:/event:/: ping 等控制行
                    continue
                if not line or line == '[DONE]':
                    if line == '[DONE]':
                        break
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get('error'):
                    raise RuntimeError('流式响应错误: ' + str(obj.get('error'))[:200])
                choices = obj.get('choices') or []
                if not choices:
                    continue
                ch = choices[0]
                if ch.get('finish_reason'):
                    finish_reason = ch['finish_reason']
                delta = ch.get('delta') or {}
                rc = delta.get('reasoning_content') or delta.get('reasoning')
                if rc:
                    reason_chars += len(rc)
                content = delta.get('content')
                if content:
                    if ttft is None:
                        ttft = time.time() - t0
                    parts.append(content)
        finally:
            resp.close()
        full_text = ''.join(parts)
        # 部分网关把思考以 <think> 标签内联在 content 里，剥掉标签避免当成弹幕发出去
        if '<think>' in full_text.lower():
            full_text = re.sub(r'<think>.*?</think>', '', full_text, flags=re.S | re.I)
        text = full_text.strip()
        self.last_meta.update({
            'finish_reason': finish_reason, 'reasoning_chars': reason_chars,
            'content_chars': len(text), 'elapsed': round(time.time() - t0, 2),
        })
        return text, (ttft if ttft is not None else time.time() - t0)

    def reply(self, system_prompt, user_text, image_data_uri=None, max_tokens=96, temperature=0.6, thinking_mode=None):
        """发送一轮对话：支持思考模式开关、视觉接口自动降级、以及思考耗尽配额空正文自动补救。"""
        tmode = thinking_mode or self.thinking_mode or 'off'
        messages = [{'role': 'system', 'content': system_prompt}]
        if image_data_uri and not self._vision_unsupported:
            content = [
                {'type': 'text', 'text': user_text},
                {'type': 'image_url', 'image_url': {'url': image_data_uri}},
            ]
        else:
            content = user_text
        messages.append({'role': 'user', 'content': content})

        mt = max(16, int(max_tokens or 96))

        def _send(with_image, dis_think, max_tok):
            if not with_image or self._vision_unsupported:
                messages[-1]['content'] = user_text
            else:
                messages[-1]['content'] = [
                    {'type': 'text', 'text': user_text},
                    {'type': 'image_url', 'image_url': {'url': image_data_uri}},
                ]
            return self.chat_stream(messages, max_tokens=max_tok, temperature=temperature, disable_thinking=dis_think)

        has_img = bool(image_data_uri and not self._vision_unsupported)
        try:
            text, ttft = _send(has_img, tmode == 'off', mt)
        except RuntimeError as e:
            msg = str(e)
            looks_like_vision_err = any(k in msg.lower() for k in
                                        ('image', 'vision', 'mmproj', 'multimodal', '不支持图片'))
            if has_img and looks_like_vision_err and not self._vision_unsupported:
                self._vision_unsupported = True
                self.log('[AI] 模型/接口不支持图片，已自动切换为纯文本对话')
                text, ttft = _send(False, tmode == 'off', mt)
            else:
                raise

        # 空正文补救：若模型把 token 花在了思考上（或疑似思考截断），自动强制关闭思考重试一次；
        # 若已是关思考仍因 length 截断为空，再用更大 token 配额重试一次。
        if not text.strip() and self.last_meta.get('reasoning_chars', 0) > 0 and tmode != 'off':
            self.log('[AI] 思考内容耗尽配额未输出正文，已自动改用「关闭思考」重试本轮')
            text, ttft = _send(False, True, max(mt, 512))
        elif not text.strip() and self.last_meta.get('finish_reason') == 'length':
            bigger_mt = min(2048, max(mt * 4, 512))
            if bigger_mt > mt:
                self.log(f'[AI] 返回因 length 截断且无正文，自动提高生成配额到 {bigger_mt} 重试一次')
                text, ttft = _send(False, tmode == 'off', bigger_mt)
        return text, ttft


# ---------------- 弹幕采集 ----------------

DEFAULT_DANMU_JS = r'''(function(){
  // webcast-chatroom___item 是真正的消息行；bottom_message 只是末尾动画克隆节点，抓它会拿到空文本或“xx 来了”
  var items = document.querySelectorAll('div[class~="webcast-chatroom___item"]');
  var out = [];
  var maxItems = __MAX__;
  for (var i = Math.max(0, items.length - maxItems); i < items.length; i++) {
    var it = items[i];
    if (!it) continue;
    if (it.querySelector('.webcast-chatroom__room-message')) continue;
    var full = (it.innerText || '').replace(/\r/g, '').trim();
    if (!full) continue;
    if (full.indexOf('欢迎来到直播间！抖音严禁未成年人') === 0) continue;
    var uspan = it.querySelector('span.v8LY0gZF') || it.querySelector('[class*="nickname"]');
    var rawU = uspan ? (uspan.innerText || '').trim() : '';
    var text = full;
    if (rawU && full.indexOf(rawU) === 0) text = full.slice(rawU.length);
    text = text.replace(/^[:：\s]+/, '').replace(/\s+/g, ' ').trim();
    var user = rawU.replace(/[:：\s]+$/, '').trim();
    if (!text) continue;
    out.push({u: user, t: text});
  }
  return out;
})()'''


def fetch_my_nickname(client):
    """读取当前登录账号昵称（localStorage 或个人主页链接纯文本），用于过滤自己发的弹幕。"""
    js = r'''(function(){
      try {
        var s = localStorage.getItem('user_info') || localStorage.getItem('user_info_passport') || '';
        if (s) {
          var o = JSON.parse(s);
          if (o && o.nickname) return String(o.nickname).trim();
        }
      } catch (e) {}
      try {
        var links = document.querySelectorAll('a[href*="/user/self"]');
        for (var i = 0; i < links.length; i++) {
          var a = links[i];
          if (a.children.length !== 0) continue;
          var t = (a.innerText || '').trim();
          if (!t || t === '我的' || t.indexOf('我的') === 0 || t.indexOf('观看') === 0 || t.indexOf('稍后') === 0) continue;
          if (t.length <= 30) return t;
        }
      } catch (e) {}
      return '';
    })()'''
    try:
        v = client.eval(js)
        return str(v or '').strip()
    except Exception:
        return ''


def fetch_recent_danmu(client, limit=20, exclude_texts=None, exclude_users=None, log_warn_once=None):
    """从直播页 DOM 抓最近弹幕，返回 [{'user':..., 'text':...}]。

    exclude_texts：本账号刚发过的文本集合（避免 AI 回复自己的弹幕）。
    """
    limit = max(10, int(limit or 20))
    js = DEFAULT_DANMU_JS.replace('__MAX__', str(limit * 2))
    try:
        rows = client.eval(js)
    except Exception as e:
        if log_warn_once:
            log_warn_once('弹幕采集异常: ' + str(e)[:100])
        return []
    if not isinstance(rows, list):
        return []
    exclude = set(exclude_texts or [])
    exclude_u = {str(x).strip() for x in (exclude_users or []) if str(x or '').strip()}
    out = []
    seen_keys = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        u = str(r.get('u') or '').strip()
        t = str(r.get('t') or '').strip()
        if u and u in exclude_u:
            continue
        if not t or len(t) > 100:
            continue
        # 排除系统提示（如"xxx 来了""xxx 关注了主播"）与主播自己刚发的内容
        if t == '来了' or (t.endswith('来了') and len(t) <= 8 and '：' not in t and ':' not in t):
            continue
        if re.match(r'^(关注了主播|点赞了|送出了|来了)|^.+\s(关注了主播|点赞了|送出了)', t) and len(t) < 25:
            continue
        if t in exclude:
            continue
        if any(self_txt and len(self_txt) >= 4 and self_txt in t for self_txt in exclude):
            continue
        key = (u, t)
        if key in seen_keys:    # 同一屏内的动画克隆节点去重
            continue
        seen_keys.add(key)
        out.append({'user': u, 'text': t})
    return out[-limit:]


# ---------------- 画面截图 ----------------

def capture_frame_cdp(client, width=640, height=360, quality=75):
    """用 CDP 直接截浏览器画面（零额外视频解码，适合 A 机弱 CPU）。返回 JPEG bytes。"""
    r = client.send('Page.captureScreenshot', {'format': 'jpeg', 'quality': int(quality)})
    data = r.get('data') if isinstance(r, dict) else None
    if not data:
        return None
    raw = base64.b64decode(data)
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert('RGB')
        im = im.resize((int(width), int(height)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format='JPEG', quality=int(quality))
        return buf.getvalue()
    except Exception:
        return raw


def _work_base():
    import sys
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def to_data_uri(jpeg_bytes):
    if not jpeg_bytes:
        return None
    return 'data:image/jpeg;base64,' + base64.b64encode(jpeg_bytes).decode('ascii')


# ---------------- 输出清洗 ----------------

def clean_reply(raw, max_chars=45):
    """清洗模型输出：去掉引号/前缀/换行，超长截断。返回空字符串表示不发。"""
    text = (raw or '').strip()
    if not text:
        return ''
    if '[NONE]' in text.upper() or text in ('无', '不用回复', '不需要回答'):
        return ''
    text = text.replace('\r', ' ').replace('\n', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    # 先去引号，再去"回复："前缀（模型常写成 "回复：xxx"）
    for _ in range(2):
        text = text.strip('"\'“”‘’「」『』')
        text = re.sub(r'^(AI|助手|场控|回复|答)[:：]\s*', '', text)
    text = text.strip('"\'“”‘’「」『』')
    # 去掉句末句号让公屏更口语化
    if len(text) > max_chars:
        cut = text[:max_chars + 1]
        # 优先在标点处截断
        pos = max(cut.rfind('。'), cut.rfind('！'), cut.rfind('？'), cut.rfind('，'), cut.rfind('~'))
        if pos >= max_chars // 2:
            text = cut[:pos]
        else:
            text = text[:max_chars].rstrip('，、；：')
    return text.strip()


# ---------------- 触发与节流（纯逻辑，便于测试） ----------------

class TriggerPolicy:
    def __init__(self, cfg):
        self.cfg = cfg
        self.danmu_buffer = collections.deque(maxlen=120)   # (ts, user, text)
        self.last_reply_at = 0.0
        self.last_attempt_at = 0.0
        self.sent_times = collections.deque(maxlen=100)     # 本模块发出的时间戳
        self.pending_question = None                         # (user, text)
        self._seen_map = {}                                  # (user, text) -> 首次见到的时间戳

    def push_danmu(self, items):
        now = time.time()
        added = []
        # 按 (昵称, 文本) 在 120 秒内去重：既能挡住 DOM 滚动窗口重复和动画克隆，
        # 又不会把“另一个观众紧接着也说好”误判成重复（旧逻辑只看文本，会误丢）
        self._seen_map = {k: ts for k, ts in self._seen_map.items() if now - ts < 120}
        for it in items:
            txt = it.get('text', '').strip()
            usr = it.get('user', '').strip()
            if not txt:
                continue
            key = (usr, txt)
            if key in self._seen_map:
                continue
            self._seen_map[key] = now
            self.danmu_buffer.append((now, usr, txt))
            added.append((usr, txt))
        return added

    def _is_question(self, text, keywords):
        low = text.lower()
        for kw in keywords:
            if kw and kw.lower() in low:
                return True
        # 纯数字刷屏不算提问（如"666""111"）
        if re.fullmatch(r'[0-9\s]+', text):
            return False
        return False

    def _cooldown_ok(self):
        cfg = self.cfg
        cooldown = float(cfg.get('cooldown', 20))
        max_per_min = int(cfg.get('max_per_minute', 2))
        now = time.time()
        # 两次请求之间至少间隔 cooldown*0.6，避免冷却刚过就连发
        if now - self.last_attempt_at < max(3.0, cooldown * 0.5):
            return False
        if now - self.last_reply_at < cooldown:
            return False
        self.sent_times = collections.deque([t for t in self.sent_times if now - t < 60], maxlen=100)
        if len(self.sent_times) >= max_per_min:
            return False
        return True

    def note_attempt(self):
        self.last_attempt_at = time.time()

    def note_success(self):
        now = time.time()
        self.last_reply_at = now
        self.last_attempt_at = now
        self.sent_times.append(now)
        self.pending_question = None

    def decide(self, new_items):
        """返回 (是否触发, 目标提问(昵称,文本) 或 None, 原因说明)"""
        if not self._cooldown_ok():
            return False, None, '冷却中或超过每分钟上限'
        keywords = self.cfg.get('keywords') or DEFAULT_TRIGGER_KEYWORDS
        # 1) 优先处理最新的一批新弹幕里的提问（取最新一条提问，回复最及时）
        for usr, txt in reversed(new_items):
            if self._is_question(txt, keywords):
                self.pending_question = (usr, txt)
                return True, self.pending_question, '弹幕提问'

        # 2) 最近窗口内的高频重复问题（3 人及以上问同一件事）
        now = time.time()
        window_sec = float(self.cfg.get('repeat_window', 60))
        recent = [t for (ts, _, t) in self.danmu_buffer if now - ts < window_sec]
        counts = collections.Counter()
        for t in recent:
            if len(t) >= 4 and self._is_question(t, keywords):
                counts[t] += 1
        hot = [(t, c) for t, c in counts.items() if c >= 3]
        if hot:
            hot.sort(key=lambda x: -x[1])
            return True, ('', hot[0][0]), '高频提问(%d次)' % hot[0][1]

        # 3) 可选的兜底补充：超过 idle_seconds 没说话且最近有主播语音（画面/进度补充）
        idle_sec = float(self.cfg.get('idle_reply_seconds', 0) or 0)
        if idle_sec > 0 and now - self.last_reply_at >= idle_sec:
            return True, None, '间隔补充'
        return False, None, '无新问题'


# ---------------- ASR 来源封装 ----------------

class WindowsCaptionSource:
    """复用 Windows 实时辅助字幕（UIA CaptionsTextBlock），零新增依赖。"""

    def __init__(self, find_block_fn, log_fn):
        self.find_block = find_block_fn
        self.log = log_fn
        self.lines = collections.deque(maxlen=300)   # (ts, text)
        self.cur = ''                                 # 当前未完成句（流式追加）
        self._tb = None
        self._processed = None
        self._overlap = 40

    def poll(self, seconds=0.3):
        end = time.time() + max(0.05, float(seconds))
        while time.time() < end:
            if self._tb is None or self._processed is None and self._should_refind():
                self._tb = self.find_block()
            if self._tb is None:
                time.sleep(min(0.5, max(0.05, end - time.time())))
                continue
            try:
                text = self._tb.Name or ''
            except Exception:
                self._tb = None
                time.sleep(0.2)
                continue
            if self._processed is None:
                self._processed = len(text)
                time.sleep(0.2)
                continue
            if len(text) < self._processed:
                self._processed = len(text)
            ws = max(0, self._processed - self._overlap)
            win = text[ws:]
            for seg in re.split(r'[\n。！？!?]', win):
                pass
            # 直接用全量尾部文本做上下文（比逐句切分更稳，不会因句末边界丢失在说的半句）
            tail = text[-600:].strip()
            self.cur = tail
            self._processed = len(text)
            time.sleep(min(0.2, max(0.0, end - time.time())))

    def _should_refind(self):
        return True

    def recent_text(self, seconds=120):
        return self.cur[-400:]

    def close(self):
        pass


class SherpaAsrSource:
    """sherpa-onnx 中文流式 ASR：WASAPI 回环采集本机播放声音 → CPU 识别 → 支持热词。

    需要：pip install sherpa-onnx pyaudiowpatch numpy
    模型文件放 model_dir（含 tokens.txt + encoder/decoder/joiner 的 .onnx）。
    """

    def __init__(self, cfg, log_fn):
        self.cfg = cfg
        self.log = log_fn
        self.lines = collections.deque(maxlen=300)   # (ts, 完整句)
        self.partial = ''
        self.full_text = ''                          # 已完成句子的累计拼接（供编码复读按游标增量扫描）
        self.q = queue.Queue(maxsize=200)
        self.stop_ev = threading.Event()
        self._recognizer = None
        self._stream = None
        self._audio_thread = None
        self._cap_pa = None
        self._cap_stream = None
        self.ok = False
        self.err_msg = ''
        self._init_engine()

    def _find_model_files(self, model_dir):
        files = [f for f in glob.glob(os.path.join(model_dir, '*.onnx'))]
        if not files:
            sub = glob.glob(os.path.join(model_dir, '**', '*.onnx'), recursive=True)
            files = sub
        def pick(kind):
            cands = [f for f in files if kind in os.path.basename(f).lower()]
            if not cands:
                return ''
            ints = [f for f in cands if 'int8' in os.path.basename(f).lower()]
            nonints = [f for f in cands if 'int8' not in os.path.basename(f).lower()]
            # 实测：int8 的 decoder/joiner 会在直播人声上产生大量叠字（如"珍珍珍珍""五五"），
            # 换成 FP32 非量化的 decoder/joiner 后同一段音频叠字归零；encoder 用 int8 体积小、速度快不受影响。
            if kind in ('decoder', 'joiner'):
                return nonints[0] if nonints else cands[0]
            return ints[0] if ints else cands[0]
        tokens = ''
        for t in glob.glob(os.path.join(model_dir, 'tokens.txt')) + glob.glob(os.path.join(model_dir, '**', 'tokens.txt'), recursive=True):
            tokens = t
            break
        return pick('encoder'), pick('decoder'), pick('joiner'), tokens

    def _init_engine(self):
        cfg = self.cfg
        try:
            import numpy  # noqa: F401
            import sherpa_onnx
        except Exception as e:
            self.err_msg = f'缺少依赖（pip install sherpa-onnx pyaudiowpatch numpy）：{e}'
            self.log('[ASR/sherpa] ' + self.err_msg)
            return
        model_dir = cfg.get('model_dir') or 'models'
        if not os.path.isabs(model_dir):
            model_dir = os.path.join(_work_base(), model_dir)
        encoder, decoder, joiner, tokens = self._find_model_files(model_dir)
        if not (encoder and decoder and joiner and tokens):
            self.err_msg = f'模型文件不全（目录 {model_dir}，需 encoder/decoder/joiner onnx 与 tokens.txt）'
            self.log('[ASR/sherpa] ' + self.err_msg)
            return
        try:
            hotwords_file = (cfg.get('hotwords_file') or '').strip()
            if hotwords_file and not os.path.isabs(hotwords_file):
                hotwords_file = os.path.join(_work_base(), hotwords_file)
            kwargs = dict(
                tokens=tokens, encoder=encoder, decoder=decoder, joiner=joiner,
                num_threads=int(cfg.get('num_threads', 2) or 2),
                sample_rate=16000, feature_dim=80,
                enable_endpoint_detection=True,
                rule1_min_trailing_silence=1.5,
                rule2_min_trailing_silence=0.9,
                rule3_min_utterance_length=12.0,
            )
            if hotwords_file and os.path.exists(hotwords_file):
                kwargs['hotwords_file'] = hotwords_file
                kwargs['hotwords_score'] = float(cfg.get('hotwords_score', 1.5) or 1.5)
                kwargs['decoding_method'] = 'modified_beam_search'
            self._recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(**kwargs)
            self._stream = self._recognizer.create_stream()
            self.ok = True
            self.log(f'[ASR/sherpa] 引擎就绪（encoder={os.path.basename(encoder)}，decoder={os.path.basename(decoder)}）')
        except Exception as e:
            self.err_msg = f'模型加载失败: {e}'
            self.log('[ASR/sherpa] ' + self.err_msg)
            return
        if (cfg.get('capture_mode') or 'loopback') == 'loopback':
            self._start_loopback_thread()

    def _start_loopback_thread(self):
        self._audio_thread = threading.Thread(target=self._loopback_worker, daemon=True, name='sherpa-audio')
        self._audio_thread.start()

    def _loopback_worker(self):
        try:
            import numpy as np
            import pyaudiowpatch as pa
        except Exception as e:
            self.log(f'[ASR/sherpa] 音频回环依赖缺失: {e}')
            return
        p = pa.PyAudio()
        self._cap_pa = p
        try:
            wasapi = p.get_host_api_info_by_type(pa.paWASAPI)
            spk = p.get_device_info_by_index(wasapi['defaultOutputDevice'])
            loop_dev = None
            for l in p.get_loopback_device_info_generator():
                if l['index'] == spk['index'] or spk['name'] in l['name']:
                    loop_dev = l
                    break
            if loop_dev is None:
                loops = list(p.get_loopback_device_info_generator())
                loop_dev = loops[0] if loops else None
            if loop_dev is None:
                self.log('[ASR/sherpa] 未找到 WASAPI 回环设备（检查系统默认扬声器）')
                return
            rate = int(loop_dev['defaultSampleRate'])
            channels = max(1, min(2, int(loop_dev['maxInputChannels'])))
            stream = p.open(format=pa.paInt16, channels=channels, rate=rate,
                            input=True, frames_per_buffer=1024,
                            input_device_index=loop_dev['index'])
            self._cap_stream = stream
            self.log(f'[ASR/sherpa] 回环采集已开始: {loop_dev["name"]} @ {rate}Hz')
            target = 16000.0
            step = float(rate) / target   # 相邻两个输出点在输入流上的间距
            carry = np.zeros(0, dtype=np.float32)
            next_pos = 0.0                # 下一点在当前缓冲里的输入下标（浮点相位，绝不重复采样）
            while not self.stop_ev.is_set():
                try:
                    data = stream.read(1024, exception_on_overflow=False)
                except Exception:
                    time.sleep(0.05)
                    continue
                pcm = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                if channels > 1:
                    pcm = pcm.reshape(-1, channels).mean(axis=1)
                # 线性插值重采样到 16kHz（精确相位推进，跨块不重采不漏采）
                if abs(rate - target) > 1.0:
                    if carry.size:
                        pcm = np.concatenate([carry, pcm])
                    pos = []
                    p = next_pos
                    while p + 1.0 < len(pcm):
                        pos.append(p)
                        p += step
                    if not pos:
                        carry = pcm
                        next_pos = p
                        continue
                    arr = np.asarray(pos, dtype=np.float64)
                    ii = arr.astype(np.int32)
                    frac = arr - ii
                    out = (pcm[ii] * (1.0 - frac) + pcm[ii + 1] * frac).astype(np.float32)
                    consumed = int(p)
                    carry = pcm[consumed:].copy()
                    next_pos = p - consumed
                    pcm = out
                if len(pcm) > 0:
                    try:
                        self.q.put_nowait(pcm.tolist())
                    except queue.Full:
                        pass
        except Exception as e:
            if not self.stop_ev.is_set():
                self.log(f'[ASR/sherpa] 回环采集异常: {e}')
        finally:
            # 流由采集线程自己关闭，避免和 close() 跨线程同时操作 PortAudio 导致卡死
            try:
                stream = locals().get('stream')
                if stream is not None:
                    try:
                        stream.stop_stream()
                    except Exception:
                        pass
                    stream.close()
            except Exception:
                pass
            try:
                p.terminate()
            except Exception:
                pass

    def _consume_one(self):
        try:
            pcm = self.q.get(timeout=0.02)
        except queue.Empty:
            return False
        self._stream.accept_waveform(16000, pcm)
        while self._recognizer.is_ready(self._stream):
            self._recognizer.decode_streams([self._stream])
        text = self._recognizer.get_result(self._stream)
        if not isinstance(text, str):
            text = getattr(text, 'text', str(text))
        text = (text or '').strip()
        self.partial = text
        if text and self._recognizer.is_endpoint(self._stream):
            self.lines.append((time.time(), text))
            clean = re.sub(r'\s+', '', text)
            self.full_text = (self.full_text + '。' + clean)[-6000:]
            self.partial = ''
            self._recognizer.reset(self._stream)
        return True

    def poll(self, seconds=0.3):
        if not self.ok:
            time.sleep(min(0.5, seconds))
            return
        deadline = time.time() + max(0.05, float(seconds))
        while time.time() < deadline:
            # 先把积压队列尽量消化，再小睡等待新音频
            progressed = self._consume_one()
            if not progressed:
                time.sleep(min(0.05, max(0.0, deadline - time.time())))

    def transcribe_file(self, wav_path, sample_rate=16000):
        """测试/录播模式：读取一个 16k wav 文件喂给识别器并返回识别文本（不依赖音频硬件）。"""
        if not self.ok:
            raise RuntimeError(self.err_msg or 'ASR 未就绪')
        import wave
        with wave.open(wav_path, 'rb') as wf:
            sr = wf.getframerate()
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
        assert sw == 2, '只支持 16-bit PCM wav'
        import numpy as np
        pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        if ch > 1:
            pcm = pcm.reshape(-1, ch).mean(axis=1)
        # 简单分块喂入，模拟流式输入
        chunk = max(1600, int(sr * 0.1))
        for i in range(0, len(pcm), chunk):
            seg = pcm[i:i + chunk]
            if sr != 16000:
                import numpy as np
                n_out = int(len(seg) * 16000.0 / sr)
                x = np.linspace(0, len(seg) - 1, n_out) if n_out > 1 else np.zeros(0)
                seg = np.interp(x, np.arange(len(seg)), seg).astype(np.float32)
            self._stream.accept_waveform(16000, seg.tolist())
            while self._recognizer.is_ready(self._stream):
                self._recognizer.decode_streams([self._stream])
        tail = self._recognizer.get_result(self._stream)
        if not isinstance(tail, str):
            tail = getattr(tail, 'text', str(tail))
        return tail

    def recent_text(self, seconds=120):
        now = time.time()
        recent = [t for (ts, t) in self.lines if now - ts <= seconds]
        txt = '。'.join(recent[-12:])
        if self.partial:
            txt = (txt + '。' + self.partial) if txt else self.partial
        return txt[-400:]

    def close(self):
        self.stop_ev.set()
        t = self._audio_thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)


# ---------------- 主循环入口（供 run_loop 调用） ----------------

class AIOrchestrator:
    def __init__(self, get_config, client, thread_safe_send, state, find_caption_block_fn, log_fn):
        self.get_config = get_config
        self.client = client
        self.send_chat = thread_safe_send
        self.state = state
        self.log = log_fn
        self.find_caption_block = find_caption_block_fn
        self.llm = None
        self.llm_sig = None
        self.asr = None
        self.asr_kind = None
        self.asr_sig = None
        self._last_asr_log_at = 0.0
        self._last_asr_log_txt = ''
        self.policy = None
        self.policy_key = None
        self.reply_path = None
        self._last_danmu_sig = None
        self._send_lock_recent = []   # 本模块刚发出去的消息（用于弹幕自过滤）
        self._seen_init = False
        self._streamer_pending = []
        self._recent_replies = collections.deque(maxlen=6)   # 最近发出的 AI 弹幕，用于提示模型避重+相似度拦截
        self._asr_seg_seen = None
        self._win_prev = ''
        self._my_nick_at = 0.0
        self._load_recent_replies_from_history()

    def _log_once(self, key, msg, interval=120):
        now = time.time()
        store = getattr(self, '_warns', None)
        if store is None:
            store = self._warns = {}
        if now - store.get(key, 0) > interval:
            store[key] = now
            self.log(msg)

    def _get_llm(self, cfg):
        tmode = cfg.get('thinking_mode') or 'off'
        sig = (cfg.get('api_base'), cfg.get('api_key'), cfg.get('model'), cfg.get('timeout'), tmode)
        if self.llm is None or self.llm_sig != sig:
            self.llm = LLMClient(cfg.get('api_base'), cfg.get('api_key'),
                                 cfg.get('model'), cfg.get('timeout') or 45, self.log, thinking_mode=tmode)
            self.llm_sig = sig
        return self.llm

    def _get_asr(self, cfg):
        global_cfg = self.get_config() or {}
        ac = global_cfg.get('asr') or {}
        kind = ac.get('provider') or 'windows'
        sig = (kind, str(ac.get('model_dir') or ''), int(ac.get('num_threads') or 2))
        if self.asr is None or self.asr_sig != sig:
            if self.asr:
                self.asr.close()
            if kind == 'sherpa':
                self.asr = SherpaAsrSource(ac, self.log)
            else:
                self.asr = WindowsCaptionSource(self.find_caption_block, self.log)
            self.asr_kind = kind
            self.asr_sig = sig
            self._last_asr_log_txt = ''
            self.log(f'[AI] 语音上下文来源切换为: {kind}')
        return self.asr

    def _report_asr(self, asr, kind):
        """把转写状态和最近识别文本写到 STATE（面板可见）；日志只写每句新断句结果，不重复刷旧句。"""
        ok = bool(getattr(asr, 'ok', True))
        err = getattr(asr, 'err_msg', '') or ''
        if kind == 'sherpa':
            status = 'sherpa 运行中（回环采集本机声音）' if ok else f'sherpa 启动失败：{err}'
        else:
            status = 'Windows 字幕运行中'
        lines = list(getattr(asr, 'lines', None) or [])
        part = getattr(asr, 'partial', '') or ''
        last_done = lines[-1][1] if lines else ''
        preview = ((last_done + '  ') if last_done else '') + part
        if kind != 'sherpa':
            try:
                preview = (asr.recent_text(seconds=60) or '')[-160:]
            except Exception:
                pass

        self.state['asr_status'] = status
        self.state['asr_full'] = (getattr(asr, 'full_text', '') or '') if kind == 'sherpa' else ''
        if preview.strip():
            self.state['asr_text'] = preview.strip()[-160:]
            self.state['asr_at'] = datetime.now().strftime('%H:%M:%S')

        # 断句后的每句话只写一次日志，基线之前的旧句不补写
        if getattr(self, '_asr_log_obj', None) is not asr:
            self._asr_log_obj = asr
            self._asr_log_n = len(lines)
        elif len(lines) < self._asr_log_n:
            self._asr_log_n = 0
        new_lines = lines[self._asr_log_n:]
        self._asr_log_n = len(lines)
        for _ts, text in new_lines[-6:]:
            if kind == 'sherpa' and text.strip():
                self.log(f'[ASR] 主播说: {text.strip()}')

    def _get_policy(self, cfg):
        key = (cfg.get('cooldown'), cfg.get('max_per_minute'))
        if self.policy is None:
            self.policy = TriggerPolicy(cfg)
        else:
            self.policy.cfg = cfg
        return self.policy

    def _write_reply_file(self, text, cfg):
        path = str(cfg.get('reply_file') or 'reply.txt').strip()
        if not os.path.isabs(path):
            path = os.path.join(_work_base(), path)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + '.tmp'
            # utf-8-sig 带 BOM：OBS 的文本（GDI+）源看到 BOM 才会按 UTF-8 读中文，否则按 GBK 乱码
            with open(tmp, 'w', encoding='utf-8-sig') as f:
                f.write(text + '\n')
            os.replace(tmp, path)
        except Exception as e:
            self._log_once('write_reply', f'[AI] 写回复文件失败: {e}')

    def run(self, stop_flag):
        try:
            self._run_inner(stop_flag)
        finally:
            if self.asr is not None:
                try:
                    self.asr.close()
                except Exception:
                    pass
                self.asr = None
                self.asr_sig = None
            self.state['asr_status'] = ''
            if getattr(self, 'aux_asr', None) is not None:
                try:
                    self.aux_asr.close()
                except Exception:
                    pass
                self.aux_asr = None

    def _ensure_aux_sherpa(self, cfg_all):
        """当编码复读单独指定用 sherpa、但 AI 上方转写选了 Windows 时，单独维持一份 sherpa 给编码复读用。"""
        ce = cfg_all.get('code_echo') or {}
        ac = cfg_all.get('asr') or {}
        need = bool(ce.get('enabled')) and str(ce.get('source') or 'windows') == 'sherpa'
        ai_kind = ac.get('provider') or 'windows'
        if ai_kind == 'sherpa' or not need:
            if getattr(self, 'aux_asr', None) is not None:
                self.aux_asr.close()
                self.aux_asr = None
            return
        if self.aux_asr is None:
            self.aux_asr = SherpaAsrSource(ac, self.log)
        self.aux_asr.poll(0.3)
        if not self.state.get('asr_status'):
            self.state['asr_status'] = ('sherpa 运行中（供编码复读）' if self.aux_asr.ok else f'sherpa 启动失败：{self.aux_asr.err_msg}')
        self.state['asr_full'] = (self.aux_asr.full_text or '') if self.aux_asr.ok else ''
        # 共用识别日志状态（若 AI 主 ASR 是 windows，则这里的断句也输出到日志）
        lines = list(self.aux_asr.lines)
        if getattr(self, '_aux_log_obj', None) is not self.aux_asr:
            self._aux_log_obj = self.aux_asr
            self._aux_log_n = len(lines)
        new_lines = lines[self._aux_log_n:]
        self._aux_log_n = len(lines)
        for _ts, text in new_lines[-4:]:
            self.log(f'[ASR] 主播说(编码源): {text.strip()}')

    def _load_recent_replies_from_history(self):
        """重启后从 ai_history.log 末尾恢复最近几条已发回复，避免刚重启又把前面说过的套话发一遍。"""
        try:
            cfg = (self.get_config() or {}).get('ai_assistant') or {}
            path = str(cfg.get('history_log') or 'ai_history.log')
            if not os.path.isabs(path):
                path = os.path.join(_work_base(), path)
            if not os.path.exists(path):
                return
            with open(path, 'rb') as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 20000))
                tail = f.read().decode('utf-8', errors='ignore')
            found = []
            for line in tail.splitlines():
                m = re.search(r'→ AI：(.+?)（[^（）]*）\s*$', line)
                if m:
                    found.append(m.group(1).strip())
            for r in found[-6:]:
                self._recent_replies.append(r)
        except Exception:
            pass

    def _abs_path(self, p):
        s = str(p or '').strip()
        if not s:
            return ''
        return s if os.path.isabs(s) else os.path.join(_work_base(), s)

    def _write_history(self, cfg, msg):
        """追加写 AI 互动历史日志（不覆盖，方便整场回查），超 3MB 自动轮转一代。"""
        path = self._abs_path(cfg.get('history_log') or 'ai_history.log')
        if not path:
            return
        try:
            if os.path.exists(path) and os.path.getsize(path) > 3 * 1024 * 1024:
                try:
                    os.replace(path, path + '.1')
                except Exception:
                    pass
            with open(path, 'a', encoding='utf-8') as f:
                f.write(f'[{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] {msg}\n')
        except Exception as e:
            self._log_once('hist_err', f'[AI] 写历史日志失败: {str(e)[:80]}')

    def _run_inner(self, stop_flag):
        self.log('[AI] AI 互动循环已启动（总开关关闭时空闲；开启后接主播话/评商品）')
        while not stop_flag.is_set():
            try:
                cfg_all = self.get_config() or {}
                cfg = cfg_all.get('ai_assistant') or {}
                kind = (cfg_all.get('asr') or {}).get('provider') or 'windows'
                if not cfg.get('enabled'):
                    # AI 关闭时：若转写来源选了 sherpa 或编码复读要用，也保持 sherpa 转写供测试/编码复读读取（不发公屏、不调大模型）
                    if kind == 'sherpa':
                        asr = self._get_asr(cfg_all)
                        asr.poll(0.5)
                        self._report_asr(asr, kind)
                        if stop_flag.wait(0.5):
                            return
                    else:
                        if self.asr is not None:
                            self.asr.close()
                            self.asr = None
                            self.asr_kind = None
                            self.asr_sig = None
                        self.state['asr_status'] = ''
                        self.state['asr_full'] = ''
                        self._ensure_aux_sherpa(cfg_all)
                        if stop_flag.wait(0.5 if getattr(self, 'aux_asr', None) is not None else 2):
                            return
                    self.policy = None
                    self._seen_init = False
                    self._streamer_pending = []
                    self._asr_seg_seen = None
                    continue

                asr = self._get_asr(cfg)
                asr.poll(0.6)
                self._report_asr(asr, kind)
                self._ensure_aux_sherpa(cfg_all)
                now = time.time()

                # 收集主播新说出的内容（作为「回主播话/评商品」的依据）
                new_segs = []
                if kind == 'sherpa':
                    segs = list(getattr(asr, 'lines', None) or [])
                    if not self._seen_init or self._asr_seg_seen is None or len(segs) < self._asr_seg_seen:
                        self._asr_seg_seen = len(segs)
                    else:
                        new_segs = [t for _, t in segs[self._asr_seg_seen:] if t.strip()]
                        self._asr_seg_seen = len(segs)
                else:
                    tail = asr.recent_text() or ''
                    if not self._seen_init:
                        self._win_prev = tail
                    elif tail != getattr(self, '_win_prev', ''):
                        prev = self._win_prev or ''
                        diff = tail[len(prev):] if prev and tail.startswith(prev) else tail[-40:]
                        self._win_prev = tail
                        if diff.strip():
                            new_segs.append(diff.strip())
                for t in new_segs:
                    self._streamer_pending.append((now, t))
                self._streamer_pending = [(ts, t) for (ts, t) in self._streamer_pending if now - ts < 90]

                policy = self._get_policy(cfg)
                # 识别/校验本账号昵称：本号发的所有弹幕（含手动发的）都不当成观众提问或他人弹幕
                my_nick = str(cfg.get('my_nickname') or '').strip() or getattr(self, '_detected_nick', '') or ''
                if not my_nick and now - getattr(self, '_my_nick_at', 0) > 20:
                    self._my_nick_at = now
                    found_nick = fetch_my_nickname(self.client)
                    if found_nick:
                        my_nick = found_nick
                        self._detected_nick = found_nick
                        self.log(f'[AI] 已识别本账号昵称「{found_nick}」，公屏里该昵称发的弹幕都会自动忽略（不会自说自话）')
                if my_nick and self.state.get('my_nickname') != my_nick:
                    self.state['my_nickname'] = my_nick
                danmu = fetch_recent_danmu(
                    self.client, limit=int(cfg.get('danmu_limit', 25) or 25),
                    exclude_texts=self._recent_self_texts(),
                    exclude_users=({my_nick} if my_nick else None),
                    log_warn_once=lambda m: self._log_once('danmu', '[AI] ' + m))

                interval = max(10.0, float(cfg.get('streamer_interval', 40) or 40))
                if not self._seen_init:
                    policy.push_danmu(danmu)
                    # 首次冷却直接视为已满足，第一次发言由 _next_streamer_at 排期控制（避免双重等待拖慢首句）
                    policy.last_reply_at = now - float(cfg.get('cooldown', 20) or 20)
                    self._seen_init = True
                    self._next_streamer_at = now + max(8.0, interval * random.uniform(0.35, 0.7))
                    rf_abs = self._abs_path(cfg.get('reply_file') or 'reply.txt')
                    his_abs = self._abs_path(cfg.get('history_log') or 'ai_history.log')
                    ch_desc = {'chat': '发公屏', 'file': '只写文件（不发公屏）', 'both': '公屏+文件'}.get(str(cfg.get('reply_channel') or 'chat'), '写文件')
                    talk_on = cfg.get('talk_streamer', True)
                    view_on = cfg.get('reply_viewers', False)
                    self.log(
                        f'[AI] 已开启：接主播话={ "开(约%d秒±15%%)" % interval if talk_on else "关" }；'
                        f'回复观众={ "开" if view_on else "关（不回其他观众弹幕）" }；'
                        f'输出={ch_desc}（{rf_abs}）；历史日志={his_abs}')
                    if stop_flag.wait(0.5):
                        return
                    continue

                new_items = policy.push_danmu(danmu)
                last_dm = new_items[-1] if new_items else (danmu[-1] if danmu and not self.state.get('ai_last_danmu') else None)
                if new_items:
                    u0, t0_txt = new_items[-1]
                    self.state['ai_last_danmu'] = (f'{u0}: ' if u0 else '') + t0_txt[:40]
                elif last_dm:
                    u0, t0_txt = last_dm.get('user', ''), last_dm.get('text', '')
                    self.state['ai_last_danmu'] = (f'{u0}: ' if u0 else '') + t0_txt[:40]

                mode = None
                question = None
                reason = ''
                focus_text = ''

                # 分支 A：回复观众提问（仅当独立开关 reply_viewers 打开时才执行）
                if cfg.get('reply_viewers', False):
                    trigger, q, r = policy.decide(new_items)
                    if trigger:
                        mode, question, reason = 'viewer', q, ('回复观众提问：' + r)
                    elif new_items:
                        u0, t0_txt = new_items[-1]
                        self._log_once('no_trig_new',
                                       f'[AI] 收到观众弹幕暂不回复（最新「{(u0 + ": ") if u0 else ""}{t0_txt[:20]}」，{r}）',
                                       interval=30)

                # 分支 B：接主播的话 / 评论主播商品（主功能）
                if mode is None and cfg.get('talk_streamer', True) and now >= self._next_streamer_at:
                    self._next_streamer_at = now + interval * random.uniform(0.85, 1.15)
                    if not policy._cooldown_ok():
                        self._next_streamer_at = now + 8.0   # 冷却没过，8 秒后再看
                    elif not self._streamer_pending:
                        self._next_streamer_at = now + 10.0  # 主播还没说新话，10 秒后再看
                        self._log_once('stream_wait_speech', '[AI] 等待主播说话：主播讲新内容后 AI 才接话（没人说话时不硬聊）', interval=180)
                    else:
                        focus_text = '；'.join(t for _, t in self._streamer_pending[-8:])[-240:]
                        self._streamer_pending.clear()
                        mode, reason = 'streamer', '接主播话/评商品'

                if not mode:
                    if stop_flag.wait(0.4):
                        return
                    continue

                if not str(cfg.get('api_base') or '').strip():
                    self._log_once('no_api', '[AI] 未填写大模型 API 地址（ai_assistant.api_base），请到面板配置后开启')
                    policy.note_attempt()
                    if stop_flag.wait(2):
                        return
                    continue

                policy.note_attempt()
                ok = self._do_one_round(cfg, asr, policy, question, reason,
                                        mode=mode, focus_text=focus_text, stop_flag=stop_flag)
                if not ok and mode == 'streamer':
                    self._next_streamer_at = time.time() + min(interval * 0.5, 25.0)
            except Exception as e:
                self.state['last_error'] = f'[AI] 运行异常: {type(e).__name__}: {str(e)[:120]}'
                self._log_once('tick_err', f'[AI] 运行异常（下轮继续）: {type(e).__name__}: {str(e)[:120]}', interval=20)
                if stop_flag.wait(1):
                    return

    def _recent_self_texts(self):
        now = time.time()
        self._send_lock_recent = [x for x in self._send_lock_recent if now - x[0] < 180]
        out = set()
        for _, t in self._send_lock_recent:
            out.add(t)
        # 共享整个程序（促销/欢迎/编码复读/AI）刚发出去的所有文本，避免 AI 把自家弹幕当观众消息
        recent = self.state.get('self_sent_recent') or []
        for ts, txt in list(recent)[-120:]:
            out.add(txt)
        return out

    @staticmethod
    def _max_sim(cand, prev_list):
        def norm(s):
            return re.sub(r'[\s，。！？、~～！!,.：:；;“”"\'‘’]', '', str(s or ''))
        nc = norm(cand)
        best_r, best_p = 0.0, ''
        for p in prev_list:
            np_ = norm(p)
            if not nc or not np_:
                continue
            r = difflib.SequenceMatcher(None, nc, np_).ratio()
            if r > best_r:
                best_r, best_p = r, p
        return best_r, best_p

    def _do_one_round(self, cfg, asr, policy, question, reason='触发', mode='viewer', focus_text='', stop_flag=None):
        max_chars = int(cfg.get('max_chars', 40) or 40)
        if mode == 'streamer':
            sys_prompt = str(cfg.get('streamer_prompt') or STREAMER_SYSTEM_PROMPT).replace('{max_chars}', str(max_chars))
        else:
            sys_prompt = str(cfg.get('system_prompt') or DEFAULT_SYSTEM_PROMPT).replace('{max_chars}', str(max_chars))

        ctx_minutes = float(cfg.get('context_minutes', 2) or 2)
        streamer_text = asr.recent_text(seconds=int(ctx_minutes * 60))
        # 弹幕上下文（fetch_recent_danmu 已排除本账号自己发过的内容）
        recent = list(policy.danmu_buffer)[-int(cfg.get('danmu_context', 20) or 20):]
        danmu_text = '\n'.join(f'{u}: {t}' if u else t for (_, u, t) in recent) or '（暂无其他观众新弹幕）'
        q_part = ''
        at_prefix = ''
        recent_ai_list = list(self._recent_replies)[-6:]
        if mode == 'streamer':
            focus_brief = (focus_text or streamer_text or '（刚在说商品）')[-80:]
            avoid_block = ''
            if recent_ai_list:
                avoid_block = (
                    '你最近已经在公屏发过的弹幕（严禁重复或只改一两个字，不要再用相同词收尾）：\n'
                    + '\n'.join(f'{i + 1}. {r}' for i, r in enumerate(recent_ai_list)) + '\n'
                )
            user_text = (
                f'主播刚才说（重点回这段话里的具体细节）：{focus_text or streamer_text or "（正在讲解商品，结合画面判断）"}\n'
                + avoid_block
                + f'其他观众弹幕氛围（只参考，绝对不要回复他们）：\n{danmu_text}\n'
                + f'商品背景：{cfg.get("product_info") or "（参考画面与主播口述）"}\n'
                + f'请换一个新角度，用一句不超过 {max_chars} 字的话回主播或点评商品；没有新东西可说就回 [NONE]。'
            )
        else:
            focus_brief = (f'{question[0]}:{question[1]}' if question else reason)[:80]
            if question:
                u, qtext = question
                if u and cfg.get('reply_at_user', True):
                    at_prefix = '@' + u + ' '
                    q_part = f'当前需要回复的观众提问（来自 {u}）：{qtext}\n'
                else:
                    q_part = f'当前需要回复的焦点问题：{qtext}\n'
            user_text = (
                q_part
                + f'其他观众最近弹幕：\n{danmu_text}\n'
                + f'主播刚说到（语音转写）：{streamer_text or "（暂无转写）"}\n'
                + f'商品信息：{cfg.get("product_info") or "（未填写，可参考画面）"}\n'
                + '请按规则决定是否回复。若回复，请控制字数。'
            )

        image_uri = None
        if cfg.get('use_vision', True):
            try:
                jpeg = capture_frame_cdp(self.client, int(cfg.get('img_width', 640)), int(cfg.get('img_height', 360)), int(cfg.get('img_quality', 75)))
                image_uri = to_data_uri(jpeg)
            except Exception as e:
                self._log_once('shot', f'[AI] 截图失败（改为纯文本）: {str(e)[:100]}')
                image_uri = None

        temperature = float(cfg.get('temperature', 0.85 if mode == 'streamer' else 0.6) or 0.8)
        try:
            t0 = time.time()
            raw, ttft = self._get_llm(cfg).reply(sys_prompt, user_text, image_data_uri=image_uri,
                                                max_tokens=int(cfg.get('max_tokens', 256) or 256),
                                                temperature=temperature,
                                                thinking_mode=cfg.get('thinking_mode') or 'off')
            reply = clean_reply(raw, max_chars=max_chars)
            elapsed = time.time() - t0
        except Exception as e:
            self._log_once('llm_err', f'[AI] 调用大模型失败: {str(e)[:180]}（下轮冷却后再试）')
            self._write_history(cfg, f'调用失败｜{reason}｜错误：{str(e)[:150]}')
            if mode == 'viewer':
                policy.last_reply_at = time.time() - float(cfg.get('cooldown', 20)) * 0.6
            return False

        if not reply:
            meta = self._get_llm(cfg).last_meta or {}
            if not (raw or '').strip():
                # 模型根本没吐出正文（如思考配额耗尽/网关截断），绝不能误报成“模型主动判断无需接话”
                self.log(f'[AI] 模型未输出正文（finish_reason={meta.get("finish_reason")}，思考字数={meta.get("reasoning_chars")}，耗时{elapsed:.1f}s），本轮跳过（非主动放弃接话）')
                self._write_history(cfg, f'空返回跳过｜{reason}｜依据：{focus_brief}｜模型未输出正文 finish_reason={meta.get("finish_reason")}（非[NONE]判断）')
            else:
                self.log(f'[AI] {reason}：模型明确回复无需接话（{elapsed:.1f}s）')
                self._write_history(cfg, f'无需接话｜{reason}｜依据：{focus_brief}｜模型回 [NONE]（跳过）')
            return False

        if mode == 'streamer':
            # 接主播话时强制去掉模型可能误加的 @xxx 前缀（绝不 @ 观众或自己的号）
            reply = re.sub(r'^@[^\s@]+\s*', '', reply).strip()
            if not reply:
                self._write_history(cfg, f'跳过｜{reason}｜清洗后为空｜依据：{focus_brief}')
                return False

        full = (at_prefix + reply).strip()
        hard_max = int(cfg.get('hard_max_chars', 60) or 60)
        if len(full) > hard_max:
            keep = max(10, hard_max - len(at_prefix))
            full = (at_prefix + reply[:keep]).rstrip('，、；：')

        # 主播互动防复读兜底：与最近发过的弹幕高度相似时，先要求模型彻底换角度重写一次；仍相似则不发送
        sim_threshold = float(cfg.get('sim_threshold', 0.58) or 0.58)
        if mode == 'streamer' and recent_ai_list:
            best_r, best_prev = self._max_sim(reply, recent_ai_list)
            if best_r >= sim_threshold:
                self.log(f'[AI] 新回复与近期弹幕相似度 {best_r:.2f} 偏高，要求模型换角度重写一次…')
                retry_prompt = (
                    user_text
                    + f'\n特别强调：你刚才那句「{full}」和已经发过的「{best_prev}」太像了，这次必须彻底换角度重写'
                      f'（比如聊具体材质做工、实际用途、送礼对象，或向主播问一个相关的小问题），'
                      f'不许再用那句里的词，只回一句不超过 {max_chars} 字的新弹幕。'
                )
                try:
                    raw2, ttft2 = self._get_llm(cfg).reply(sys_prompt, retry_prompt, image_data_uri=None,
                                                         max_tokens=int(cfg.get('max_tokens', 96) or 96),
                                                         temperature=0.95)
                    reply2 = clean_reply(raw2, max_chars=max_chars)
                    if reply2:
                        reply2 = re.sub(r'^@[^\s@]+\s*', '', reply2).strip()
                    if reply2:
                        r2, _ = self._max_sim(reply2, recent_ai_list)
                        if r2 < sim_threshold:
                            reply, full = reply2, reply2[:hard_max]
                            self.log(f'[AI] 重写成功（新相似度 {r2:.2f}），采用新版')
                            best_r = r2
                except Exception as e:
                    self._log_once('retry_err', f'[AI] 重写请求失败: {str(e)[:100]}')
                best_r_after, _ = self._max_sim(reply, recent_ai_list)
                if best_r_after >= sim_threshold:
                    self.log(f'[AI] 重写后仍与近期弹幕相似（{best_r_after:.2f}），为避免公屏刷屏已拦截不发')
                    self._write_history(cfg, f'相似拦截｜主播说≈「{focus_brief}」→ 候选「{full}」与近期弹幕重复，未发送')
                    return False

        channel = str(cfg.get('reply_channel') or 'chat')   # chat / file / both
        if cfg.get('always_write_file', True) or channel in ('file', 'both'):
            self._write_reply_file(full, cfg)

        sent_ok = False
        result_tag = '已写文件'
        if channel in ('chat', 'both'):
            # 给编码复读和其他自动发言让路：编码刚发出去 5 秒内 AI 不插话，任意程序消息 4 秒内不叠发
            now = time.time()
            last_code = float(self.state.get('last_code_ts') or 0)
            last_any = float(self.state.get('last_sent_ts') or 0)
            wait = random.uniform(1.5, 3.0)
            if now - last_code < 8:
                wait = max(wait, last_code + 5.0 - now)
            if now - last_any < 4:
                wait = max(wait, last_any + 4.0 - now)
            wait = min(max(0.0, wait), 15.0)
            if wait > 0:
                if stop_flag is not None:
                    if stop_flag.wait(wait):
                        return False
                else:
                    time.sleep(wait)
            try:
                self.send_chat(self.client, full)
                self._send_lock_recent.append((time.time(), full))
                self._send_lock_recent.append((time.time(), reply))
                sent_ok = True
                result_tag = ('公屏+文件' if channel == 'both' else '已发公屏')
            except Exception as e:
                self.log(f'[AI] 发公屏失败: {str(e)[:120]}')
                result_tag = '发公屏失败(已写文件)'

        policy.note_success()
        self.state['ai_count'] = self.state.get('ai_count', 0) + 1
        self.state['last_ai_reply'] = full[:40]
        self.state['last_ai_at'] = datetime.now().strftime('%H:%M:%S')
        if mode == 'streamer':
            self._recent_replies.append(full)
        self.log(f'[AI] {reason}（首字{ttft:.2f}s，总{elapsed:.1f}s）→ {full} [{result_tag}]')
        if mode == 'streamer':
            self._write_history(cfg, f'接主播话/评商品｜主播说≈「{focus_brief}」→ AI：{full}（{result_tag}）')
        else:
            self._write_history(cfg, f'回观众｜问题：{focus_brief} → AI：{full}（{result_tag}）')
        return True
