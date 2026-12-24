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
import glob
import io
import json
import os
import queue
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

# 弹幕中常见的"提问/求购"信号，用于判断值不值得触发 AI 回复
DEFAULT_TRIGGER_KEYWORDS = [
    '?', '？', '多少', '价格', '多少钱', '几块', '怎么买', '咋买', '链接', '小黄车',
    '尺码', '码数', '尺寸', '多大', '多高', '几号', '编码', '哪一款', '哪个', '哪款',
    '颜色', '材质', '发货', '包邮', '运费', '退换', '售后', '优惠', '券',
]


# ---------------- LLM 客户端 ----------------

class LLMClient:
    """OpenAI 兼容的 HTTP 客户端（B 机 llama-server / 云端 OpenAI 兼容服务）。"""

    def __init__(self, api_base, api_key='', model='qwen3-vl-8b', timeout=45, log_fn=print):
        self.api_base = (api_base or '').strip().rstrip('/')
        self.api_key = (api_key or '').strip()
        self.model = model or 'qwen3-vl-8b'
        self.timeout = float(timeout or 45)
        self.log = log_fn
        self._vision_unsupported = False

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

    def chat_stream(self, messages, max_tokens=96, temperature=0.6):
        """流式请求并拼成完整文本返回。返回 (文本, 首字延迟秒数)。"""
        payload = {
            'model': self.model,
            'messages': messages,
            'stream': True,
            'max_tokens': int(max_tokens),
            'temperature': float(temperature),
        }
        t0 = time.time()
        ttft = None
        parts = []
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
                if not line or line == '[DONE]':
                    if line == '[DONE]':
                        break
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                choices = obj.get('choices') or []
                if not choices:
                    continue
                delta = choices[0].get('delta') or {}
                # 兼容 llama.cpp 返回 content 或 reasoning_content 字段差异：只取正文 content
                content = delta.get('content')
                if content:
                    if ttft is None:
                        ttft = time.time() - t0
                    parts.append(content)
        finally:
            resp.close()
        return ''.join(parts).strip(), (ttft if ttft is not None else time.time() - t0)

    def reply(self, system_prompt, user_text, image_data_uri=None, max_tokens=96):
        """发送一轮对话。若带图被服务端拒绝，自动降级为纯文本重试一次（兼容纯文本大模型）。"""
        messages = [{'role': 'system', 'content': system_prompt}]
        if image_data_uri and not self._vision_unsupported:
            content = [
                {'type': 'text', 'text': user_text},
                {'type': 'image_url', 'image_url': {'url': image_data_uri}},
            ]
        else:
            content = user_text
        messages.append({'role': 'user', 'content': content})

        try:
            return self.chat_stream(messages, max_tokens=max_tokens)
        except RuntimeError as e:
            msg = str(e)
            has_image = isinstance(content, list)
            looks_like_vision_err = any(k in msg.lower() for k in
                                        ('image', 'vision', 'mmproj', 'multimodal', '不支持图片'))
            if has_image and looks_like_vision_err and not self._vision_unsupported:
                self._vision_unsupported = True
                self.log('[AI] 模型/接口不支持图片，已自动切换为纯文本对话')
                messages[-1]['content'] = user_text
                return self.chat_stream(messages, max_tokens=max_tokens)
            raise


# ---------------- 弹幕采集 ----------------

DEFAULT_DANMU_JS = r'''(function(){
  var items = document.querySelectorAll('div.webcast-chatroom___bottom_message');
  var out = [];
  var maxItems = __MAX__;
  for (var i = Math.max(0, items.length - maxItems); i < items.length; i++) {
    var it = items[i];
    if (!it) continue;
    var uspan = it.querySelector('span.v8LY0gZF');
    var user = uspan ? (uspan.innerText || '').trim() : '';
    var full = (it.innerText || '').replace(/\r/g, '').trim();
    if (!full) continue;
    var text = full;
    if (user && full.indexOf(user) === 0) text = full.slice(user.length);
    text = text.replace(/^[:：\s]+/, '').replace(/\s+/g, ' ').trim();
    out.push({u: user, t: text});
  }
  return out;
})()'''


def fetch_recent_danmu(client, limit=20, exclude_texts=None, log_warn_once=None):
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
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        u = str(r.get('u') or '').strip()
        t = str(r.get('t') or '').strip()
        if not t or len(t) > 100:
            continue
        # 排除系统提示（如"xxx 来了""xxx 关注了主播"）与主播自己刚发的内容
        if t.endswith('来了') and len(t) <= 15:
            continue
        if re.match(r'^.+\s(关注了主播|点赞了|送出了).*$', t) and len(t) < 25:
            continue
        if t in exclude:
            continue
        if any(self_txt and len(self_txt) >= 4 and self_txt in t for self_txt in exclude):
            continue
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

    def push_danmu(self, items):
        now = time.time()
        added = []
        # 用尾部比对增量，避免重复把同一条弹幕塞进缓冲区
        last_known = [t for (_, _, t) in list(self.danmu_buffer)[-10:]]
        for it in items:
            txt = it.get('text', '').strip()
            usr = it.get('user', '').strip()
            if not txt:
                continue
            # 若已出现在最近缓冲里且不是最新一条，忽略
            if txt in last_known[-6:]:
                continue
            self.danmu_buffer.append((now, usr, txt))
            last_known.append(txt)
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
            # 优先 int8 的 encoder（小、CPU 快），decoder/joiner 取常规即可
            cands = [f for f in files if kind in os.path.basename(f).lower()]
            if not cands:
                return ''
            if kind == 'encoder':
                nonint8 = [f for f in cands if 'int8' not in os.path.basename(f).lower()]
                # i5 双核：体积不大的非量化 encoder 精度更好；若 >200MB 则选 int8
                for f in nonint8:
                    if os.path.getsize(f) < 250 * 1024 * 1024:
                        return f
            ints = [f for f in cands if 'int8' in os.path.basename(f).lower()]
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
                rule1_min_trailing_silence=1.8,
                rule2_min_trailing_silence=1.0,
                rule3_min_utterance_length=20.0,
            )
            if hotwords_file and os.path.exists(hotwords_file):
                kwargs['hotwords_file'] = hotwords_file
                kwargs['hotwords_score'] = float(cfg.get('hotwords_score', 1.5) or 1.5)
                kwargs['decoding_method'] = 'modified_beam_search'
            self._recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(**kwargs)
            self._stream = self._recognizer.create_stream()
            self.ok = True
            self.log(f'[ASR/sherpa] 引擎就绪（encoder={os.path.basename(encoder)}）')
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
            ratio = target / float(rate)
            carry = np.zeros(0, dtype=np.float32)
            while not self.stop_ev.is_set():
                try:
                    data = stream.read(1024, exception_on_overflow=False)
                except Exception:
                    time.sleep(0.1)
                    continue
                pcm = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                if channels > 1:
                    pcm = pcm.reshape(-1, channels).mean(axis=1)
                # 线性插值重采样到 16kHz（纯 numpy，无额外依赖）
                if abs(rate - target) > 1.0:
                    if carry.size:
                        pcm = np.concatenate([carry, pcm])
                    n_out = int(len(pcm) * ratio)
                    if n_out < 2:
                        carry = pcm
                        continue
                    pos = np.arange(n_out, dtype=np.float32) / ratio
                    idx = np.minimum(pos.astype(np.int32), len(pcm) - 2)
                    frac = pos - idx
                    out = pcm[idx] * (1 - frac) + pcm[idx + 1] * frac
                    consumed = int(pos[-1])
                    carry = pcm[consumed:]
                    pcm = out
                if len(pcm) > 0:
                    try:
                        self.q.put_nowait(pcm.tolist())
                    except queue.Full:
                        pass
        except Exception as e:
            self.log(f'[ASR/sherpa] 回环采集异常: {e}')
        finally:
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
        try:
            if self._cap_stream:
                self._cap_stream.stop_stream()
                self._cap_stream.close()
        except Exception:
            pass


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
        self.policy = None
        self.policy_key = None
        self.reply_path = None
        self._last_danmu_sig = None
        self._send_lock_recent = []   # 本模块刚发出去的消息（用于弹幕自过滤）
        self._seen_init = False

    def _log_once(self, key, msg):
        now = time.time()
        store = getattr(self, '_warns', None)
        if store is None:
            store = self._warns = {}
        if now - store.get(key, 0) > 120:
            store[key] = now
            self.log(msg)

    def _get_llm(self, cfg):
        sig = (cfg.get('api_base'), cfg.get('api_key'), cfg.get('model'), cfg.get('timeout'))
        if self.llm is None or self.llm_sig != sig:
            self.llm = LLMClient(cfg.get('api_base'), cfg.get('api_key'),
                                 cfg.get('model'), cfg.get('timeout') or 45, self.log)
            self.llm_sig = sig
        return self.llm

    def _get_asr(self, cfg):
        global_cfg = self.get_config() or {}
        ac = global_cfg.get('asr') or {}
        kind = ac.get('provider') or 'windows'
        if self.asr is None or self.asr_kind != kind:
            if self.asr:
                self.asr.close()
            if kind == 'sherpa':
                self.asr = SherpaAsrSource(ac, self.log)
            else:
                self.asr = WindowsCaptionSource(self.find_caption_block, self.log)
            self.asr_kind = kind
            self.log(f'[AI] 语音上下文来源切换为: {kind}')
        return self.asr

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
        self.log('[AI] AI 互动循环已启动（默认关闭，面板开启后立即生效）')
        while not stop_flag.is_set():
            try:
                cfg_all = self.get_config() or {}
                cfg = cfg_all.get('ai_assistant') or {}
                if not cfg.get('enabled'):
                    self.policy = None
                    self._seen_init = False   # 重新开启时不回复开启前的旧弹幕
                    if stop_flag.wait(2):
                        return
                    continue

                # 驱动 ASR 采集（sherpa 需持续消费音频队列），并拉取最近弹幕
                asr = self._get_asr(cfg)
                asr.poll(0.8)

                policy = self._get_policy(cfg)
                danmu = fetch_recent_danmu(
                    self.client, limit=int(cfg.get('danmu_limit', 25) or 25),
                    exclude_texts=self._recent_self_texts(),
                    log_warn_once=lambda m: self._log_once('danmu', '[AI] ' + m))
                # 首次开启/恢复时只建基线，不触发（不翻旧弹幕）
                if not self._seen_init:
                    policy.push_danmu(danmu)
                    self._seen_init = True
                    if stop_flag.wait(0.5):
                        return
                    continue

                new_items = policy.push_danmu(danmu)
                trigger, question, reason = policy.decide(new_items)
                if not trigger:
                    if stop_flag.wait(0.3):
                        return
                    continue

                if not str(cfg.get('api_base') or '').strip():
                    self._log_once('no_api', '[AI] 未填写大模型 API 地址（ai_assistant.api_base），请到面板配置后开启')
                    policy.note_attempt()
                    if stop_flag.wait(2):
                        return
                    continue

                policy.note_attempt()
                self._do_one_round(cfg, asr, policy, question, reason)
            except Exception as e:
                self._log_once('tick_err', f'[AI] 运行异常（下轮继续）: {str(e)[:120]}')
                if stop_flag.wait(1):
                    return

    def _recent_self_texts(self):
        now = time.time()
        self._send_lock_recent = [x for x in self._send_lock_recent if now - x[0] < 180]
        out = set()
        for _, t in self._send_lock_recent:
            out.add(t)
        return out

    def _do_one_round(self, cfg, asr, policy, question, reason='触发'):
        max_chars = int(cfg.get('max_chars', 40) or 40)
        sys_prompt = str(cfg.get('system_prompt') or DEFAULT_SYSTEM_PROMPT).replace('{max_chars}', str(max_chars))
        # 若用户自己写了字数要求，不覆盖；占位符 {max_chars} 会被替换

        ctx_minutes = float(cfg.get('context_minutes', 2) or 2)
        streamer_text = asr.recent_text(seconds=int(ctx_minutes * 60))
        # 弹幕上下文
        recent = list(policy.danmu_buffer)[-int(cfg.get('danmu_context', 20) or 20):]
        danmu_text = '\n'.join(f'{u}: {t}' if u else t for (_, u, t) in recent) or '（暂无新弹幕）'
        q_part = ''
        at_prefix = ''
        if question:
            u, qtext = question
            if u and cfg.get('reply_at_user', True):
                at_prefix = '@' + u + ' '
                q_part = f'当前需要回复的观众提问（来自 {u}）：{qtext}\n'
            else:
                q_part = f'当前需要回复的焦点问题：{qtext}\n'

        user_text = (
            q_part
            + f'最近弹幕：\n{danmu_text}\n'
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

        try:
            t0 = time.time()
            raw, ttft = self._get_llm(cfg).reply(sys_prompt, user_text, image_data_uri=image_uri, max_tokens=int(cfg.get('max_tokens', 96) or 96))
            reply = clean_reply(raw, max_chars=max_chars)
            elapsed = time.time() - t0
        except Exception as e:
            self._log_once('llm_err', f'[AI] 调用大模型失败: {str(e)[:180]}（下轮冷却后再试）')
            policy.last_reply_at = time.time() - float(cfg.get('cooldown', 20)) * 0.6
            return

        if not reply:
            self.log(f'[AI] 模型判断无需回复（{reason}，{elapsed:.1f}s）')
            policy.last_reply_at = time.time() - float(cfg.get('cooldown', 20)) * 0.5
            return

        # 回复观众时加 @昵称（at_user 配置可关）；超长时保留 @ 但截断正文
        full = (at_prefix + reply).strip()
        hard_max = int(cfg.get('hard_max_chars', 60) or 60)
        if len(full) > hard_max:
            keep = max(10, hard_max - len(at_prefix))
            full = (at_prefix + reply[:keep]).rstrip('，、；：')

        channel = str(cfg.get('reply_channel') or 'chat')   # chat / file / both
        # 写 reply.txt（OBS 文本源/场控记录）：both 或 file，或始终备份
        if cfg.get('always_write_file', True) or channel in ('file', 'both'):
            self._write_reply_file(full, cfg)
        sent_ok = False
        if channel in ('chat', 'both'):
            try:
                self.send_chat(self.client, full)
                self._send_lock_recent.append((time.time(), full))
                self._send_lock_recent.append((time.time(), reply))
                sent_ok = True
            except Exception as e:
                self.log(f'[AI] 发公屏失败: {str(e)[:120]}')
        policy.note_success()
        self.state['ai_count'] = self.state.get('ai_count', 0) + 1
        self.state['last_ai_reply'] = full[:40]
        self.state['last_ai_at'] = datetime.now().strftime('%H:%M:%S')
        self.log(f'[AI] {reason}（首字{ttft:.2f}s，总{elapsed:.1f}s）→ {full}' + (' [已发公屏]' if sent_ok else ' [已写文件]'))
